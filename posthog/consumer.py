from typing import Any, Optional
import json
import logging
import time
from threading import Thread

from ._ai_content_removal import fit_ai_event, serialized_properties_size
from ._event_limit import EventLimit, FixedEventLimit
from posthog._logging import _configure_posthog_logging
from posthog.capture_compression import CaptureCompression
from posthog.capture_send import (
    _CAPTURE_AI_V1_PATH,
    _CAPTURE_V1_PATH,
    _capture_loss_message,
    _send_v1_batch,
)
from posthog.request import (
    USER_AGENT as _USER_AGENT,
    DatetimeSerializer,
)

from queue import Empty


# Capture's request body limit. An analytics event larger than this can never
# be accepted, so the SDK drops it locally; anything smaller is sent, and
# capture reports an event over its own per-event limit in the response.
MAX_MSG_SIZE = 10 * 1024 * 1024

# Not used by the SDK; kept so existing imports keep working. The AI lane's
# limit is its `AiEventCap`.
AI_MAX_PROPERTIES_SIZE = 8 * 1024 * 1024
AI_ENVELOPE_HEADROOM = 64 * 1024
AI_MAX_MSG_SIZE = AI_MAX_PROPERTIES_SIZE + AI_ENVELOPE_HEADROOM

# A batch closes before it appends an event that would take it past this, so
# a request carries at most this much event data, or one larger event alone.
# Half of capture's request body limit, which applies before decompression.
BATCH_SIZE_LIMIT = 5 * 1024 * 1024

_configure_posthog_logging()


def _serialized_event_size(event: Any) -> int:
    return len(json.dumps(event, cls=DatetimeSerializer, allow_nan=False).encode())


class _DrainSignal:
    """Wake queue consumers while one or more drain requests are active."""

    def __init__(self, queue) -> None:
        self._queue = queue
        self._requests = 0

    def request(self) -> None:
        with self._queue.not_empty:
            self._requests += 1
            self._queue.not_empty.notify_all()

    def complete(self) -> None:
        with self._queue.not_empty:
            self._requests -= 1
            self._queue.not_empty.notify_all()

    def stop(self, consumer, drain: bool) -> None:
        """Publish a consumer stop under the queue's dequeue lock."""
        with self._queue.not_empty:
            consumer.running = False
            consumer._drain_on_stop = drain
            self._queue.not_empty.notify_all()

    def wait_until_inactive_or_work(self, consumer) -> None:
        with self._queue.not_empty:
            while self._requests and not self._queue._qsize() and consumer.running:
                self._queue.not_empty.wait()

    @property
    def requested(self) -> bool:
        with self._queue.mutex:
            return self._requests > 0

    def draining(self, consumer) -> bool:
        with self._queue.mutex:
            return self._requests > 0 and (consumer.running or consumer._drain_on_stop)

    def get(self, timeout: float, consumer=None):
        """Get an item, or wake with ``Empty`` when draining or stopping."""
        with self._queue.not_empty:
            deadline = time.monotonic() + timeout
            while True:
                draining = self._requests > 0 and (
                    consumer is None or consumer.running or consumer._drain_on_stop
                )
                if consumer is not None and not consumer.running and not draining:
                    raise Empty
                if self._queue._qsize():
                    break
                if draining:
                    raise Empty
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Empty
                self._queue.not_empty.wait(remaining)
            item = self._queue._get()
            self._queue.not_full.notify()
            return item


class Consumer(Thread):
    """Consumes the messages from the client's queue."""

    log = logging.getLogger("posthog")

    def __init__(
        self,
        queue,
        api_key,
        flush_at=100,
        host=None,
        on_error=None,
        flush_interval=5.0,
        retries=3,
        timeout: float = 15,
        historical_migration=False,
        endpoint=_CAPTURE_V1_PATH,
        max_msg_size=MAX_MSG_SIZE,
        capture_compression=CaptureCompression.NONE,
    ):
        """Create a consumer thread."""
        Thread.__init__(self)
        # Make consumer a daemon thread so that it doesn't block program exit
        self.daemon = True
        self.flush_at = flush_at
        self.flush_interval = flush_interval
        self.api_key = api_key
        self.host = host
        self.on_error = on_error
        self.queue = queue
        self.endpoint = endpoint
        # The AI lane replaces this with its AiEventCap after construction.
        self._size_limit: EventLimit = FixedEventLimit(max_msg_size)
        self.capture_compression = capture_compression
        self._sdk_info = _USER_AGENT
        self._drain_signal: Optional[_DrainSignal] = None
        self._drain_on_stop = False
        # It's important to set running in the constructor: if we are asked to
        # pause immediately after construction, we might set running to True in
        # run() *after* we set it to False in pause... and keep running
        # forever.
        self.running = True
        self.retries = max(0, retries)
        self.timeout = timeout
        self.historical_migration = historical_migration
        # Upload outcomes, read by flush() to stop when sends make no progress.
        self._uploads_succeeded = 0
        self._uploads_failed = 0

    @property
    def max_msg_size(self) -> int:
        return self._size_limit.limit()

    @max_msg_size.setter
    def max_msg_size(self, value: int) -> None:
        """Pin a fixed limit; on the AI lane this stops learning and size resends for this consumer."""
        self._size_limit = FixedEventLimit(value)

    def run(self):
        """Runs the consumer."""
        self.log.debug("consumer is running...")
        while self.running:
            self.upload()
            if self._drain_signal is not None:
                self._drain_signal.wait_until_inactive_or_work(self)

        self.log.debug("consumer exited.")

    def pause(self):
        """Pause the consumer without admitting additional queued work."""
        self._pause(drain=False)

    def _pause(self, drain: bool) -> None:
        if self._drain_signal is not None:
            self._drain_signal.stop(self, drain)
        else:
            self.running = False
            self._drain_on_stop = drain

    def upload(self):
        """Upload the next batch of items, return whether successful."""
        success = False
        batch = self.next()
        if len(batch) == 0:
            return False

        try:
            if not self._can_upload():
                return False
            try:
                self.request(batch)
                success = True
                self._uploads_succeeded += 1
            except Exception as e:
                success = False
                self._uploads_failed += 1
                if self.on_error:
                    try:
                        self.on_error(e, batch)
                    except Exception as callback_error:
                        self.log.error("on_error handler failed: %s", callback_error)
                else:
                    self.log.error(_capture_loss_message(e, len(batch), self.endpoint))
        finally:
            # mark items as acknowledged from queue
            for item in batch:
                self.queue.task_done()

        return success

    def _set_drain_signal(self, drain_signal: _DrainSignal) -> None:
        self._drain_signal = drain_signal

    def _draining(self) -> bool:
        return (
            self._drain_signal.draining(self)
            if self._drain_signal is not None
            else False
        )

    def _can_upload(self) -> bool:
        if self._drain_signal is None:
            return self.running or self._drain_on_stop
        # This lock-protected check is the request admission point. A request
        # admitted before a stop may finish on the daemon consumer, but a stop
        # prevents any later buffered or queued batch from being admitted.
        with self.queue.mutex:
            return self.running or self._drain_on_stop

    def next(self):
        """Return the next batch of items to upload."""
        queue = self.queue
        items: list[Any] = []

        start_time = time.monotonic()
        total_size = 0
        pending_items = 0

        try:
            while len(items) < self.flush_at:
                # While draining we take only what is already queued, never waiting
                # for `flush_interval` to elapse or for `flush_at` to be reached.
                draining = self._draining()
                if not self.running and not draining:
                    break
                remaining = self.flush_interval - (time.monotonic() - start_time)
                if not draining and remaining <= 0:
                    break

                try:
                    if self._drain_signal is not None:
                        item = self._drain_signal.get(
                            timeout=0 if draining else remaining,
                            consumer=self,
                        )
                    else:
                        item = queue.get(block=True, timeout=remaining)
                    pending_items += 1
                    ai_event = self.endpoint == _CAPTURE_AI_V1_PATH and isinstance(
                        item, dict
                    )
                    try:
                        item_size = _serialized_event_size(item)
                        capped_size = (
                            serialized_properties_size(item) if ai_event else item_size
                        )
                    except Exception:
                        # Callback-modified events can still contain invalid mapping
                        # keys or circular references. Never log the payload here.
                        self.log.error(
                            "Unable to serialize queued event for sizing, dropping."
                        )
                        queue.task_done()
                        pending_items -= 1
                        continue
                    max_msg_size = self.max_msg_size
                    if ai_event and capped_size > max_msg_size:
                        fitted = fit_ai_event(item, capped_size, max_msg_size, self.log)
                        if fitted is not None:
                            item, capped_size = fitted
                            item_size = _serialized_event_size(item)
                    if capped_size > max_msg_size:
                        # Log only name and size: AI events may carry unredacted
                        # multimodal payloads that must not leak into logs.
                        self.log.error(
                            "Event %s (%d bytes) exceeds the %dKiB limit for %s, dropping.",
                            item.get("event") if isinstance(item, dict) else type(item),
                            capped_size,
                            max_msg_size // 1024,
                            self.endpoint,
                        )
                        queue.task_done()
                        pending_items -= 1
                        continue
                    if items and total_size + item_size > BATCH_SIZE_LIMIT:
                        self._return_to_queue_head(item)
                        pending_items -= 1
                        self.log.debug("hit batch size limit (size: %d)", total_size)
                        break
                    items.append(item)
                    total_size += item_size
                    if total_size >= BATCH_SIZE_LIMIT:
                        self.log.debug("hit batch size limit (size: %d)", total_size)
                        break
                except Empty:
                    break
        except BaseException:
            for _ in range(pending_items):
                queue.task_done()
            raise

        if not self._can_upload():
            for _ in range(pending_items):
                queue.task_done()
            return []

        return items

    def _return_to_queue_head(self, item) -> None:
        """Put a dequeued event back at the head of the queue for the next batch.

        The event stays counted in ``unfinished_tasks``, because it was never
        marked done. Keeping it in the queue, not in the consumer, means a
        stop, a discard or a fork accounts for it like any other queued event.
        """
        queue = self.queue
        with queue.not_empty:
            queue.queue.appendleft(item)
            queue.not_empty.notify()

    def request(self, batch):
        """Upload the batch to this consumer's `endpoint` with the capture v1
        partial-retry submitter."""
        _send_v1_batch(
            self.api_key,
            self.host,
            batch,
            compression=self.capture_compression,
            timeout=self.timeout,
            max_retries=self.retries,
            historical_migration=self.historical_migration,
            sdk_info=self._sdk_info,
            path=self.endpoint,
            event_limit=self._size_limit,
        )
