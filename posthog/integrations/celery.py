"""
Integration for `celery`_ to capture task lifecycle events and exceptions with PostHog.

.. _celery: https://pypi.org/project/celery/

Features:
- Hooks into Celery signals to automatically capture task lifecycle events
  (started, success, failure, retry, published) and exceptions.
- Lifecycle events include Celery-specific properties such as task ID, task name,
  queue, retry count, duration, Celery version etc.
- Any custom events captured inside a task (via ``client.capture``) are automatically
  enriched with the same Celery-specific properties via context tags.
- Propagates PostHog context (distinct ID, session ID, tags, context options)
  from the producer process to the worker process.

Supports Celery 4.0+ (Message Protocol Version 2).

Usage
-----

.. code-block:: python

    from posthog import Posthog
    from posthog.integrations.celery import PosthogCeleryIntegration

    # ... init Posthog client

    integration = PosthogCeleryIntegration()
    integration.instrument()

    # ... publish tasks or run workers ...

    integration.shutdown()
    posthog.shutdown()

See ``examples/celery_integration.py`` for a complete working example.

Supported task states for event emission:
    - ``published``
    - ``started``
    - ``success``
    - ``failure``
    - ``retry``

Event properties:
    All lifecycle and exception events include the following properties:

    - ``celery_task_id`` -- unique task ID
    - ``celery_task_name`` -- registered task name
    - ``celery_state`` -- lifecycle state (started, success, failure, etc.)
    - ``celery_hostname`` -- worker hostname
    - ``celery_exchange`` -- broker exchange
    - ``celery_routing_key`` -- broker routing key
    - ``celery_queue`` -- broker queue name
    - ``celery_retry_count`` -- number of retries so far
    - ``celery_version`` -- installed Celery library version
    - ``celery_task_duration_ms`` -- task wall-clock duration in milliseconds
      (present on terminal states: success, failure, retry)

    Additional properties on specific states:

    - **failure**: ``error_type``, ``error_message``
    - **retry**: ``celery_reason``
"""

import atexit
import json
import logging
import time
from collections.abc import Mapping
from typing import Any, Callable, Optional, cast

from .. import contexts
from ..client import Client
from ..exception_utils import (
    _ExceptionCaptureMetadata,
    _capture_exception_with_metadata,
)
from ..tracing._context import _enrich_span


CONTEXT_DISTINCT_ID_HEADER = "X-POSTHOG-DISTINCT-ID"
CONTEXT_SESSION_ID_HEADER = "X-POSTHOG-SESSION-ID"
CONTEXT_TAGS_HEADER = "X-POSTHOG-CONTEXT-TAGS"
CONTEXT_OPTIONS_HEADER = "X-POSTHOG-CONTEXT-OPTIONS"

logger = logging.getLogger("posthog")


class PosthogCeleryIntegration:
    """Celery integration that captures task lifecycle events and exceptions.

    Args:
        client: Optional ``Client`` instance. When provided, all events and
            exceptions are captured through this client rather than the
            global ``posthog`` module. Don't skip this if using a custom flag
            definition cache provider, and pass the custom ``Client`` instance
            here initialized with the custom provider so fork safety for that
            provider is handled correctly.
        capture_exceptions: Whether to capture task exceptions via
            ``capture_exception`` (default ``True``).
        capture_task_lifecycle_events: Whether to emit lifecycle events of the task
            such as "started", "success", "failure" etc. (default ``True``).
        propagate_context: Whether to propagate PostHog context (distinct
            ID, session ID, tags, context options) from the producer to the
            worker via task headers (default ``True``).
        task_filter: Optional callback ``(task_name, task_properties) -> bool`` expected to
            return ``False`` if a given task should not be tracked.
    """

    def __init__(
        self,
        client: Optional[Client] = None,
        capture_exceptions: bool = True,
        capture_task_lifecycle_events: bool = True,
        propagate_context: bool = True,
        task_filter: Optional[Callable[[Optional[str], dict[str, Any]], bool]] = None,
    ):
        self.client = client
        self.capture_exceptions = capture_exceptions
        self.capture_task_lifecycle_events = capture_task_lifecycle_events
        self.propagate_context = propagate_context
        self.task_filter = task_filter

        self._instrumented = False
        self._shut_down = False
        self._signals: Optional[Any] = None
        self._celery_version: Optional[str] = None

    def instrument(self) -> None:
        """Connect Celery signal handlers to capture task events and exceptions.
        Call this after initializing the PostHog client and this integration.

        If Celery runs on a single host, reinstrumenting in worker children is
        not strictly necessary because the PostHog client and this integration
        are fork-safe. If Celery workers run across multiple hosts, each worker
        process must initialize PostHog, this integration, and call
        ``instrument()``. Celery provides ``worker_process_init`` signal to help
        with this.
        """
        if self._instrumented:
            return

        from celery import signals
        from celery import __version__ as celery_version

        self._shut_down = False
        self._signals = signals
        self._celery_version = celery_version

        signals.task_prerun.connect(self._on_task_prerun, weak=False)
        signals.task_success.connect(self._on_task_success, weak=False)
        signals.task_failure.connect(self._on_task_failure, weak=False)
        signals.task_retry.connect(self._on_task_retry, weak=False)
        signals.task_postrun.connect(self._on_task_postrun, weak=False)
        signals.before_task_publish.connect(self._on_before_task_publish, weak=False)
        signals.after_task_publish.connect(self._on_after_task_publish, weak=False)

        signals.worker_process_shutdown.connect(
            self._on_worker_process_shutdown, weak=False
        )
        atexit.register(self.shutdown)

        self._instrumented = True

    def _disconnect_signals(self) -> None:
        if not self._instrumented or not self._signals:
            return

        self._signals.task_prerun.disconnect(self._on_task_prerun)
        self._signals.task_success.disconnect(self._on_task_success)
        self._signals.task_failure.disconnect(self._on_task_failure)
        self._signals.task_retry.disconnect(self._on_task_retry)
        self._signals.task_postrun.disconnect(self._on_task_postrun)
        self._signals.before_task_publish.disconnect(self._on_before_task_publish)
        self._signals.after_task_publish.disconnect(self._on_after_task_publish)

        self._signals.worker_process_shutdown.disconnect(
            self._on_worker_process_shutdown
        )

        self._signals = None
        self._instrumented = False

    def uninstrument(self) -> None:
        """Disconnect Celery signal handlers and unregister exit cleanup.

        Do not use directly, call `shutdown()` instead.
        """
        self._disconnect_signals()
        atexit.unregister(self.shutdown)

    def shutdown(self) -> None:
        """Disconnect all signal handlers registered by ``instrument()``, flush all pending events
        and cleanly shutdown the integration.

        ``shutdown()`` is also registered on ``worker_process_shutdown`` and ``atexit`` signals,
        but there is no guarantee those will always be called, so we strongly recommend calling
        it manually when the integration is no longer needed to avoid data loss.
        """
        if self._shut_down:
            return

        try:
            self._disconnect_signals()

            if self.client:
                self.client.flush()
            else:
                from .. import flush

                flush()

            self.uninstrument()
            self._shut_down = True
        except Exception:
            logger.exception("Failed to shut down PostHog Celery integration")

    def _on_worker_process_shutdown(self, *args, **kwargs) -> None:
        self.shutdown()

    def _on_before_task_publish(self, *args, **kwargs):
        try:
            if not self.propagate_context:
                return

            headers = kwargs.get("headers")
            if not isinstance(headers, dict):
                return

            distinct_id = contexts.get_context_distinct_id()
            session_id = contexts.get_context_session_id()
            tags = contexts.get_tags()
            options = contexts.get_context_options()

            posthog_headers: dict[str, str] = {}
            if distinct_id:
                posthog_headers[CONTEXT_DISTINCT_ID_HEADER] = distinct_id
            if session_id:
                posthog_headers[CONTEXT_SESSION_ID_HEADER] = session_id
            if tags:
                posthog_headers[CONTEXT_TAGS_HEADER] = json.dumps(tags, default=str)
            if options:
                posthog_headers[CONTEXT_OPTIONS_HEADER] = json.dumps(
                    options, default=str
                )

            if posthog_headers:
                headers.update(posthog_headers)
                # https://github.com/celery/celery/issues/4875
                # In Celery protocol v2, top-level custom headers do not
                # reliably appear in task.request.headers on the worker.
                # Only headers nested inside headers["headers"] survive.
                # Both sentry-sdk and dd-trace-py use this same workaround.
                headers.setdefault("headers", {}).update(posthog_headers)
        except Exception:
            logger.exception(
                "Failed to propagate PostHog context in before_task_publish"
            )

    def _on_after_task_publish(self, *args, **kwargs):
        try:
            if not self.capture_task_lifecycle_events:
                return

            sender = kwargs.get(
                "sender"
            )  # contains task name for publish events, NOT task object
            headers = kwargs.get("headers")
            task_id = headers.get("id") if isinstance(headers, dict) else None

            sender_properties = {
                "celery_task_id": task_id,
                "celery_task_name": sender,
                "celery_state": "published",
                "celery_exchange": kwargs.get("exchange"),
                "celery_routing_key": kwargs.get("routing_key"),
                "celery_hostname": None,  # Not available at publish time (no worker assigned yet)
                "celery_retry_count": headers.get("retries")
                if isinstance(headers, dict)
                else None,
                "celery_version": self._celery_version,
            }

            if self._should_track(sender, sender_properties):
                self._capture_event(
                    "celery task published", properties=sender_properties
                )
        except Exception:
            logger.exception(
                "Failed to capture Celery after_task_publish lifecycle event"
            )

    def _on_task_prerun(self, *args, **kwargs):
        context_manager = None
        try:
            task_id = kwargs.get("task_id")
            if not task_id:
                return

            sender = kwargs.get("sender")
            request = getattr(sender, "request", None)
            context_tags = self._extract_propagated_tags(request)
            context_options = self._extract_propagated_options(request)
            task_properties = self._build_task_properties(
                sender=sender,
                task_id=task_id,
                state="started",
            )
            task_name = task_properties.get("celery_task_name")

            if request is not None:
                context_manager = contexts.new_context(
                    fresh=True,  # to prevent context bleed across tasks
                    capture_exceptions=False,  # We capture them in _on_task_failure
                    client=self.client,
                )
                context_manager.__enter__()
                request._posthog_ctx = context_manager
                request._posthog_start = time.monotonic()

            self._apply_propagated_identity(request)
            self._enrich_task_span(task_id)

            # The task's own celery_* values win: tags propagated from a task
            # that published this one carry that task's values.
            merged_tags = {**context_tags, **task_properties}
            for key, value in merged_tags.items():
                contexts.tag(key, value)
            for key, value in context_options.items():
                contexts.set_context_option(key, value)

            if self.capture_task_lifecycle_events and self._should_track(
                task_name, task_properties
            ):
                self._capture_event("celery task started", properties=task_properties)
        except Exception:
            logger.exception("Failed to process Celery task_prerun")
            if context_manager is not None:
                try:
                    context_manager.__exit__(None, None, None)
                except Exception:
                    pass

    @staticmethod
    def _enrich_task_span(task_id: str) -> None:
        try:
            from opentelemetry.trace import get_current_span

            span = get_current_span()
            attributes = getattr(span, "attributes", None)
            if (
                isinstance(attributes, Mapping)
                and attributes.get("celery.task_id") == task_id
            ):
                _enrich_span(span)
        except ImportError:
            pass
        except Exception:
            logger.debug("Failed to read current Celery task span", exc_info=True)

    def _on_task_success(self, *args, **kwargs):
        self._handle_task_end("success", **kwargs)

    def _on_task_failure(self, *args, **kwargs):
        self._handle_task_end("failure", **kwargs)

    def _on_task_retry(self, *args, **kwargs):
        self._handle_task_end(
            "retry",
            extra_properties={
                "celery_reason": str(kwargs.get("reason")),
            },
            **kwargs,
        )

    def _exit_task_context(self, request: Any) -> None:
        try:
            ctx = getattr(request, "_posthog_ctx", None)
            if ctx is not None:
                request._posthog_ctx = None
                ctx.__exit__(None, None, None)
        except Exception:
            logger.exception("Failed to exit PostHog context for Celery task")

    def _on_task_postrun(self, *args, **kwargs) -> None:
        # Ignore and Reject send no success, failure, or retry signal (except
        # non-requeued Reject on Celery 5.7+), so the context entered in
        # task_prerun may still be open here.
        try:
            request = getattr(kwargs.get("sender"), "request", None)
            self._exit_task_context(request)
        except Exception:
            logger.exception("Failed to process Celery task_postrun")

    def _handle_task_end(
        self,
        state: str,
        extra_properties: Optional[dict[str, Any]] = None,
        **kwargs,
    ) -> None:
        sender = kwargs.get("sender")
        request = getattr(sender, "request", None)

        try:
            task_id = kwargs.get("task_id")
            if task_id is None:
                task_id = getattr(request, "id", None)

            task_properties = self._build_task_properties(
                sender=sender,
                task_id=task_id,
                state=state,
            )
            if extra_properties:
                task_properties.update(extra_properties)

            self._add_duration(request, task_properties)

            exception = kwargs.get("exception")
            if exception:
                task_properties["error_type"] = type(exception).__name__
                task_properties["error_message"] = str(exception)

            self._capture_task_end(state, task_properties, exception)
        except Exception:
            logger.exception("Failed to process Celery %s state", state)
        finally:
            self._exit_task_context(request)

    def _capture_task_end(
        self, state: str, task_properties: dict, exception: Any
    ) -> None:
        task_name = task_properties.get("celery_task_name")
        should_track = False
        if self.capture_task_lifecycle_events or (
            exception and self.capture_exceptions
        ):
            should_track = self._should_track(task_name, task_properties)

        if exception and self.capture_exceptions and should_track:
            self._capture_exception(exception)

        if self.capture_task_lifecycle_events and should_track:
            self._capture_event(f"celery task {state}", properties=task_properties)

    def _apply_propagated_identity(self, request: Any) -> None:
        headers = self._extract_headers(request)
        distinct_id = headers.get(CONTEXT_DISTINCT_ID_HEADER)
        if distinct_id:
            contexts.identify_context(str(distinct_id))

        session_id = headers.get(CONTEXT_SESSION_ID_HEADER)
        if session_id:
            contexts.set_context_session(str(session_id))

    def _extract_propagated_tags(self, request: Any) -> dict[str, Any]:
        return self._extract_propagated_json(request, CONTEXT_TAGS_HEADER)

    def _extract_propagated_options(self, request: Any) -> dict[str, Any]:
        return self._extract_propagated_json(request, CONTEXT_OPTIONS_HEADER)

    def _extract_propagated_json(self, request: Any, header: str) -> dict[str, Any]:
        headers = self._extract_headers(request)

        raw = headers.get(header)
        if not isinstance(raw, (str, bytes, bytearray)):
            return {}

        try:
            parsed = json.loads(raw)
        except Exception:
            return {}

        if isinstance(parsed, dict):
            return parsed
        return {}

    def _extract_headers(self, request: Any) -> dict[str, Any]:
        if request is None:
            return {}

        # On the Celery worker, request.headers maps to the nested
        # message["headers"]["headers"] dict (see celery#4875), which is
        # where _on_before_task_publish places PostHog context headers.
        headers = getattr(request, "headers", None)
        if isinstance(headers, dict):
            return headers

        if isinstance(request, dict):
            dict_headers = request.get("headers")
            if isinstance(dict_headers, dict):
                return dict_headers

        return {}

    def _build_task_properties(
        self,
        sender=None,
        task_id=None,
        state=None,
    ) -> dict[str, Any]:
        request = getattr(sender, "request", None)
        delivery_info = getattr(request, "delivery_info", None)
        delivery_info = delivery_info if isinstance(delivery_info, dict) else {}

        properties = {
            "celery_task_id": task_id,
            "celery_task_name": getattr(sender, "name", None),
            "celery_state": state,
            "celery_hostname": getattr(request, "hostname", None),
            "celery_exchange": delivery_info.get("exchange"),
            "celery_routing_key": delivery_info.get("routing_key"),
            "celery_queue": delivery_info.get("queue"),
            "celery_retry_count": getattr(request, "retries", None),
            "celery_version": self._celery_version,
        }
        return properties

    def _add_duration(self, request: Any, task_properties: dict[str, Any]) -> None:
        start_time = getattr(request, "_posthog_start", None)
        if start_time is not None:
            task_properties["celery_task_duration_ms"] = round(
                (time.monotonic() - start_time) * 1000.0, 3
            )

    def _should_track(
        self, task_name: Optional[str], task_properties: dict[str, Any]
    ) -> bool:
        if self.task_filter:
            return bool(self.task_filter(task_name, task_properties))
        return True

    def _capture_event(self, event: str, properties: dict[str, Any]) -> None:
        if self.client:
            self.client.capture(event, properties=properties)
        else:
            from posthog import capture

            capture(event, properties=properties)

    def _capture_exception(self, exception: Exception) -> None:
        capture_metadata: _ExceptionCaptureMetadata = {
            "level": "error",
            "source": "celery.task_failure",
            "mechanism": {"type": "task", "handled": False},
        }
        if self.client:
            _capture_exception_with_metadata(self.client, exception, capture_metadata)
        else:
            from posthog import capture_exception

            cast(Any, capture_exception)(exception, _capture_metadata=capture_metadata)


__all__ = [
    "PosthogCeleryIntegration",
]
