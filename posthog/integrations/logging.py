"""
Integration for Python's standard :mod:`logging` module, which sends log records to
PostHog error tracking as exceptions.

Usage
-----

Add the handler to a logger. It captures records at ``ERROR`` and above by default:

.. code-block:: python

    import logging

    from posthog.integrations.logging import PosthogLoggingHandler

    logging.getLogger().addHandler(PosthogLoggingHandler())

    logger = logging.getLogger(__name__)
    logger.error("Payment failed for order %s", order_id)  # captured
    logger.warning("Retrying payment")  # not captured

In Django, name the handler in the ``LOGGING`` setting:

.. code-block:: python

    LOGGING = {
        "version": 1,
        "handlers": {
            "console": {"class": "logging.StreamHandler"},
            "posthog": {
                "class": "posthog.integrations.logging.PosthogLoggingHandler",
                "level": "ERROR",
            },
        },
        "root": {"handlers": ["console", "posthog"], "level": "INFO"},
    }

Which client captures
---------------------

Without a ``client`` argument, the handler uses the global client configured through
``posthog.api_key`` (or ``posthog.project_api_key``). It looks the client up for each
record, so it can be created before PostHog is configured, which is what Django does
with the ``LOGGING`` setting. Records logged before a key is set are dropped.

To capture through a ``Posthog`` instance instead, pass it as ``client``. In a
``LOGGING`` dict, reference it with ``"client": "ext://myproject.analytics.posthog"``.

What gets captured
------------------

- A record with an exception (``logger.exception()``, or ``exc_info=``) is captured as
  that exception, with its own traceback.
- A record without one is captured as an exception whose type names the logging call
  site, such as ``Logger error (myproject.payments.charge)``, and whose value is the log
  message. Its stack trace ends at the line that called the logger. Using the call site
  as the type keeps messages that interpolate ids or URLs in one issue.

Each event carries ``$exception_level`` from the record's level, ``mechanism.type``
``logger``, ``mechanism.handled`` ``true``, ``$exception_source`` ``python.logging``,
and the properties ``logger_name`` and ``log_message``. Distinct ID, tags and other
context come from the active PostHog context, as with ``capture_exception()``.

An exception that PostHog already captured, for example in the Django middleware, is
not sent again when it is also logged.

Leave a record out with a standard :class:`logging.Filter`. The handler never captures
records logged by the PostHog SDK itself.

When the client has ``enable_exception_autocapture_rate_limiting`` set, the handler
rate limits per exception type with the client's
``exception_autocapture_bucket_size``, ``exception_autocapture_refill_rate`` and
``exception_autocapture_refill_interval_seconds``.
"""

import logging
import os
import sys
import threading
from typing import TYPE_CHECKING, Any, Optional, Union

from ..bucketed_rate_limiter import BucketedRateLimiter
from ..consumer import Consumer
from ..exception_utils import (
    _ExceptionCaptureMetadata,
    _ExceptionMechanismMetadata,
    _capture_exception_with_metadata,
    construct_artificial_traceback,
    exception_is_already_captured,
    get_type_name,
)
from ..poller import Poller

if TYPE_CHECKING:
    from types import FrameType

    from ..client import Client


_SOURCE = "python.logging"

# Records the SDK logs about itself, often from inside a capture, so capturing them
# could loop. The directory comes from this file so the posthoganalytics mirror,
# which is the same code under another package name, skips its own files.
_SDK_LOGGER = "posthog"
_SDK_DIRECTORY = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + os.sep

_log = logging.getLogger(_SDK_LOGGER)

_CAPTURED_RECORD_ATTR = "_posthog_captured"

# Set while this thread is capturing a record. A record that the capture itself
# causes, from any logger, is dropped instead of starting another capture.
_capturing = threading.local()


class _LoggedError(Exception):
    """Stands in for an exception when a log record carries none."""


class PosthogLoggingHandler(logging.Handler):
    """Logging handler that captures log records as PostHog exceptions.

    Args:
        level: The lowest level the handler captures. Defaults to ``logging.ERROR``.
        client: The ``Client`` to capture with. Defaults to the global client,
            looked up for each record.
    """

    def __init__(
        self,
        level: Union[int, str] = logging.ERROR,
        client: Optional["Client"] = None,
    ) -> None:
        super().__init__(level)
        self.client = client
        self._rate_limiter: Optional[BucketedRateLimiter] = None
        self._rate_limiter_client: Optional["Client"] = None
        self._rate_limiter_lock = threading.Lock()
        self._warned_no_client = False

    def emit(self, record: logging.LogRecord) -> None:
        if (
            getattr(_capturing, "active", False)
            # The same record reaches this handler again when it is attached
            # to a logger and to one of that logger's ancestors.
            or getattr(record, _CAPTURED_RECORD_ATTR, False)
            or _is_sdk_record(record)
        ):
            return

        _capturing.active = True
        try:
            setattr(record, _CAPTURED_RECORD_ATTR, True)
            self._capture(record)
        except Exception:
            self.handleError(record)
        finally:
            _capturing.active = False

    def _capture(self, record: logging.LogRecord) -> None:
        client = self._resolve_client()
        if client is None:
            return

        message = record.getMessage()
        call_site = _find_call_site(record)
        exc_info = record.exc_info
        mechanism: _ExceptionMechanismMetadata = {"type": "logger", "handled": True}

        exception: Any
        rate_limit_key: Any
        if exc_info and exc_info[1] is not None:
            error = exc_info[1]
            if exception_is_already_captured(error):
                return
            rate_limit_key = get_type_name(type(error))
            if error.__traceback__ is not None:
                exception = error
            elif call_site is not None:
                # Logged without being raised, as in `logger.error(msg,
                # exc_info=error)`: the stack is where it was logged.
                construct_artificial_traceback(error, innermost_frame=call_site)
                exception = error
            else:
                # Passing the bare exception would make the SDK build a stack
                # from this handler's frames, so send it without one.
                exception = (type(error), error, None)
        else:
            error_type = _logged_error_type(record, call_site)
            # The class is new for each record, so the key is its name.
            rate_limit_key = get_type_name(error_type)
            error = error_type(message)
            if call_site is not None:
                construct_artificial_traceback(error, innermost_frame=call_site)
                exception = error
            else:
                exception = (error_type, error, None)
            mechanism["synthetic"] = True

        if self._is_rate_limited(client, rate_limit_key):
            _log.info(
                "Skipping logged exception because of client rate limiting. exception=%s",
                rate_limit_key,
            )
            return

        capture_metadata: _ExceptionCaptureMetadata = {
            "level": _exception_level(record.levelno),
            "source": _SOURCE,
            "mechanism": mechanism,
        }
        _capture_exception_with_metadata(
            client,
            exception,
            capture_metadata,
            properties={
                "logger_name": record.name,
                "log_message": message,
            },
        )

    def _resolve_client(self) -> Optional["Client"]:
        if self.client is not None:
            return self.client

        # Read at call time: the global client and key are module attributes that
        # are usually set after this handler is created.
        from .. import api_key, default_client, project_api_key, setup

        if default_client is not None:
            return default_client
        if (project_api_key or "").strip() or (api_key or "").strip():
            return setup()

        # Creating the global client now would fix it to an empty key, even after
        # the application sets one, so the record is dropped instead.
        if not self._warned_no_client:
            self._warned_no_client = True
            _log.warning(
                "PosthogLoggingHandler dropped a log record because no PostHog client "
                "is configured. Set posthog.api_key, or pass client= to the handler."
            )
        return None

    def _is_rate_limited(self, client: "Client", key: Any) -> bool:
        if not getattr(client, "enable_exception_autocapture_rate_limiting", False):
            return False

        with self._rate_limiter_lock:
            if self._rate_limiter is None or self._rate_limiter_client is not client:
                self._rate_limiter = BucketedRateLimiter(
                    bucket_size=client.exception_autocapture_bucket_size,
                    refill_rate=client.exception_autocapture_refill_rate,
                    refill_interval_seconds=client.exception_autocapture_refill_interval_seconds,
                )
                self._rate_limiter_client = client
            rate_limiter = self._rate_limiter

        return rate_limiter.consume_rate_limit(key)


def _is_sdk_record(record: logging.LogRecord) -> bool:
    # Both checks, because an application's own modules and loggers can also be
    # named `posthog`, as in the PostHog app, which uses the posthoganalytics mirror.
    if (
        (record.name == _SDK_LOGGER or record.name.startswith(_SDK_LOGGER + "."))
        and record.pathname
        and os.path.abspath(record.pathname).startswith(_SDK_DIRECTORY)
    ):
        return True
    # The SDK's background threads send events and poll flags. A record they
    # cause, such as an HTTP retry warning, would be sent by the same threads.
    return isinstance(threading.current_thread(), (Consumer, Poller))


def _find_call_site(record: logging.LogRecord) -> Optional["FrameType"]:
    """Return the frame that logged ``record``, if it is on this thread's stack.

    Logging records the caller it chose, after skipping its own frames and honoring
    ``stacklevel``, as the record's path, line and function. Finding that frame
    gives a stack that ends where the application logged.
    """
    # A record handed over by a QueueHandler is emitted on another thread, so the
    # frame that logged it is not on this stack.
    if record.thread is not None and record.thread != threading.get_ident():
        return None

    frame: Optional["FrameType"] = sys._getframe(1)
    while frame is not None:
        code = frame.f_code
        if (
            frame.f_lineno == record.lineno
            and code.co_name == record.funcName
            and code.co_filename == record.pathname
        ):
            return frame
        frame = frame.f_back
    return None


def _logged_error_type(
    record: logging.LogRecord, call_site: Optional["FrameType"]
) -> type:
    module = None
    if call_site is not None:
        module = call_site.f_globals.get("__name__")
    if not isinstance(module, str):
        module = record.module

    name = "Logger %s (%s.%s)" % (record.levelname.lower(), module, record.funcName)
    # A module of None keeps the serialized exception from naming this module.
    namespace: dict[str, Any] = {"__module__": None, "__qualname__": name}
    return type(name, (_LoggedError,), namespace)


_LEVELS: tuple[tuple[int, Any], ...] = (
    (logging.CRITICAL, "fatal"),
    (logging.ERROR, "error"),
    (logging.WARNING, "warning"),
    (logging.INFO, "info"),
)


def _exception_level(levelno: int) -> Any:
    """Map a numeric level, including custom ones, to the nearest exception level."""
    for threshold, level in _LEVELS:
        if levelno >= threshold:
            return level
    return "debug"


__all__ = [
    "PosthogLoggingHandler",
]
