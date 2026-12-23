from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Optional

from ._async_request import async_send_v1_batch
from ._ai_content_removal import fit_ai_event_async, serialized_properties_size_async
from ._event_limit import EventLimit
from .capture_compression import CaptureCompression
from .capture_event import _EventDefaults
from .capture_send import (
    _CAPTURE_AI_V1_PATH,
    _CAPTURE_V1_PATH,
    _capture_loss_message,
)
from .consumer import BATCH_SIZE_LIMIT
from .request import DatetimeSerializer

_STOP = object()
_PROCESSING_EVENT = contextvars.ContextVar(
    "posthog_async_processing_event", default=False
)


def _is_processing_event() -> bool:
    return _PROCESSING_EVENT.get()


async def _run_outside_processing_event(awaitable):
    token = _PROCESSING_EVENT.set(False)
    try:
        return await awaitable
    finally:
        _PROCESSING_EVENT.reset(token)


@dataclass(frozen=True)
class _QueuedEvent:
    event: dict[str, Any]
    context: contextvars.Context
    defaults: Optional[_EventDefaults] = None


async def _invoke_callback(callback, *args):
    if inspect.iscoroutinefunction(callback):
        return await callback(*args)
    result = await asyncio.to_thread(callback, *args)
    if inspect.isawaitable(result):
        return await result
    return result


# True while an SDK-invoked `on_error` runs, so a capture that fails inside the
# callback logs instead of re-entering it.
_IN_ON_ERROR: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "posthog_in_on_error", default=False
)


async def _report_capture_failure(
    on_error: Optional[Callable[..., Any]],
    log: logging.Logger,
    error: Exception,
    batch: list[dict[str, Any]],
    endpoint: str,
) -> None:
    """Hand a failed send to `on_error`, or log one aggregate line without one."""
    if on_error is None or _IN_ON_ERROR.get():
        log.error(_capture_loss_message(error, max(1, len(batch)), endpoint))
        return
    token = _IN_ON_ERROR.set(True)
    try:
        await _invoke_callback(on_error, error, batch)
    except Exception as callback_error:
        log.error("on_error handler failed (%s)", type(callback_error).__name__)
    finally:
        _IN_ON_ERROR.reset(token)


async def _serialized_event_size(event: dict[str, Any]) -> int:
    serialized = await asyncio.to_thread(
        json.dumps, event, cls=DatetimeSerializer, allow_nan=False
    )
    return len(serialized.encode())


class _AsyncConsumer:
    """Consume an asyncio queue and upload capture batches."""

    log = logging.getLogger("posthog")

    def __init__(
        self,
        queue: asyncio.Queue[Any],
        api_key: str,
        *,
        host: Optional[str],
        on_error: Optional[Callable[[Exception, list[dict[str, Any]]], Any]],
        process_event: Callable[
            [dict[str, Any], Optional[_EventDefaults]],
            Awaitable[Optional[dict[str, Any]]],
        ],
        flush_at: int,
        flush_interval: float,
        retries: int,
        timeout: float,
        historical_migration: bool,
        capture_compression: CaptureCompression,
        size_limit: EventLimit,
        endpoint: str = _CAPTURE_V1_PATH,
    ) -> None:
        self.queue = queue
        self.api_key = api_key
        self.host = host
        self.on_error = on_error
        self.process_event = process_event
        self.flush_at = flush_at
        self.flush_interval = flush_interval
        self.retries = max(0, retries)
        self.timeout = timeout
        self.historical_migration = historical_migration
        self.capture_compression = capture_compression
        self.endpoint = endpoint
        self.size_limit = size_limit
        self._carryover: Optional[tuple[dict[str, Any], int, int]] = None
        self._flush_event = asyncio.Event()

    async def run(self) -> None:
        self.log.debug("async consumer is running")
        try:
            while True:
                batch, stop = await self.next()
                if batch:
                    await self.upload(batch)
                if stop:
                    return
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.log.error(
                "async consumer stopped after an unexpected %s", type(error).__name__
            )
        finally:
            if self._carryover is not None:
                self._carryover = None
                self.queue.task_done()
            self.log.debug("async consumer exited")

    def request_flush(self) -> None:
        self._flush_event.set()

    async def _get_or_flush(self, timeout: float) -> tuple[Any, bool]:
        get_task = asyncio.create_task(self.queue.get())
        flush_task = asyncio.create_task(self._flush_event.wait())
        returned_item = False
        try:
            try:
                done, _ = await asyncio.wait(
                    {get_task, flush_task},
                    timeout=timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for task in (get_task, flush_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(get_task, flush_task, return_exceptions=True)

            if get_task in done:
                item = get_task.result()
                returned_item = True
                return item, False
            if flush_task in done:
                self._flush_event.clear()
                return None, True
            return None, False
        finally:
            # A cancelled caller may never receive an already dequeued item.
            if (
                not returned_item
                and get_task.done()
                and not get_task.cancelled()
                and get_task.exception() is None
            ):
                self.queue.task_done()

    async def _process_queued_event(
        self, queued: _QueuedEvent
    ) -> Optional[dict[str, Any]]:
        token = _PROCESSING_EVENT.set(True)
        try:
            return await self.process_event(queued.event, queued.defaults)
        finally:
            _PROCESSING_EVENT.reset(token)

    async def upload(self, batch: list[dict[str, Any]]) -> None:
        try:
            await self.request(batch)
        except Exception as error:
            await _report_capture_failure(
                self.on_error, self.log, error, batch, self.endpoint
            )
        finally:
            for _ in batch:
                self.queue.task_done()

    async def next(self) -> tuple[list[dict[str, Any]], bool]:
        items: list[dict[str, Any]] = []
        total_size = 0
        stop = False
        pending_items = 0
        started = asyncio.get_running_loop().time()

        try:
            if self._carryover is not None:
                # The cap may have dropped since the event was carried over.
                carryover = self._carryover
                self._carryover = None
                pending_items += 1
                carried = await self._fit_to_limit(*carryover)
                if carried is None:
                    self.queue.task_done()
                    pending_items -= 1
                else:
                    items.append(carried[0])
                    total_size = carried[1]

            while len(items) < self.flush_at:
                remaining = self.flush_interval - (
                    asyncio.get_running_loop().time() - started
                )
                if remaining <= 0:
                    break

                queued, flush_requested = await self._get_or_flush(remaining)
                if flush_requested or queued is None:
                    break

                pending_items += 1
                if queued is _STOP:
                    self.queue.task_done()
                    pending_items -= 1
                    stop = True
                    break

                try:
                    process_task = queued.context.run(
                        asyncio.create_task, self._process_queued_event(queued)
                    )
                    item = await process_task
                except Exception as error:
                    self.log.error(
                        "unable to process queued event, dropping (%s)",
                        type(error).__name__,
                    )
                    self.queue.task_done()
                    pending_items -= 1
                    continue

                if item is None:
                    self.queue.task_done()
                    pending_items -= 1
                    continue

                ai_event = self.endpoint == _CAPTURE_AI_V1_PATH
                try:
                    item_size = await _serialized_event_size(item)
                    capped_size = (
                        await serialized_properties_size_async(item)
                        if ai_event
                        else item_size
                    )
                except Exception:
                    self.log.error(
                        "unable to serialize queued event for sizing, dropping"
                    )
                    self.queue.task_done()
                    pending_items -= 1
                    continue

                fitted = await self._fit_to_limit(item, item_size, capped_size)
                if fitted is None:
                    self.queue.task_done()
                    pending_items -= 1
                    continue
                item, item_size, capped_size = fitted

                if items and total_size + item_size > BATCH_SIZE_LIMIT:
                    self._carryover = (item, item_size, capped_size)
                    pending_items -= 1
                    self.log.debug("hit async batch size limit (size: %d)", total_size)
                    break

                items.append(item)
                total_size += item_size
        except BaseException:
            # Mirror Consumer.next(): release dequeued events not returned for
            # upload so cancellation or unexpected errors cannot stall queue.join().
            for _ in range(pending_items):
                self.queue.task_done()
            raise

        return items, stop

    async def _fit_to_limit(
        self, item: dict[str, Any], item_size: int, capped_size: int
    ) -> Optional[tuple[dict[str, Any], int, int]]:
        """The event and its sizes once within the current limit, with its AI
        content removed if that is what fits it, or None after logging a drop."""
        max_msg_size = self.size_limit.limit()
        if self.endpoint == _CAPTURE_AI_V1_PATH and capped_size > max_msg_size:
            fitted = await fit_ai_event_async(item, capped_size, max_msg_size, self.log)
            if fitted is not None:
                item, capped_size = fitted
                item_size = await _serialized_event_size(item)

        if capped_size > max_msg_size:
            # Log only name and size: AI events may carry unredacted
            # multimodal payloads that must not leak into logs.
            self.log.error(
                "Event %s (%d bytes) exceeds the %d byte limit for %s, dropping.",
                item.get("event"),
                capped_size,
                max_msg_size,
                self.endpoint,
            )
            return None
        return item, item_size, capped_size

    async def request(self, batch: list[dict[str, Any]]) -> None:
        await async_send_v1_batch(
            self.api_key,
            self.host,
            batch,
            compression=self.capture_compression,
            timeout=self.timeout,
            max_retries=self.retries,
            historical_migration=self.historical_migration,
            path=self.endpoint,
            event_limit=self.size_limit,
        )


class _AsyncLane:
    """One capture queue, the consumer tasks that drain it, and the endpoint they post to.

    The client owns one lane per traffic class (analytics, AI), so each gets
    its own backpressure, timeout, size cap and compression.
    """

    def __init__(
        self,
        *,
        name: str,
        max_queue_size: int,
        endpoint: str,
        size_limit: EventLimit,
        timeout: float,
        capture_compression: CaptureCompression,
    ) -> None:
        self.name = name
        self.queue: asyncio.Queue[Any] = asyncio.Queue(max_queue_size)
        self.endpoint = endpoint
        self.size_limit = size_limit
        self.timeout = timeout
        self.capture_compression = capture_compression
        self.consumers: list[_AsyncConsumer] = []
        self.worker_tasks: list[asyncio.Task[None]] = []

    def pending_items(self) -> int:
        return int(getattr(self.queue, "_unfinished_tasks", self.queue.qsize()))
