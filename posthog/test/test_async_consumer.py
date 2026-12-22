from __future__ import annotations

import asyncio
import contextvars
import json
import logging
from unittest import mock

import pytest

from posthog._async_consumer import _AsyncConsumer, _QueuedEvent
from posthog.capture_compression import CaptureCompression
from posthog._event_limit import FixedEventLimit
from posthog.capture_send import _CAPTURE_AI_V1_PATH
from posthog.consumer import MAX_MSG_SIZE


def make_consumer(*, retries: int) -> _AsyncConsumer:
    return _AsyncConsumer(
        asyncio.Queue(),
        "test-key",
        host="https://example.com",
        on_error=None,
        process_event=mock.AsyncMock(side_effect=lambda event, defaults: event),
        flush_at=100,
        flush_interval=1,
        retries=retries,
        timeout=3,
        historical_migration=False,
        capture_compression=CaptureCompression.NONE,
        size_limit=FixedEventLimit(MAX_MSG_SIZE),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("run_worker", [False, True], ids=["wait", "worker"])
async def test_get_or_flush_cancels_waiters_on_cancellation(run_worker):
    consumer = make_consumer(retries=0)
    consumer.flush_interval = 60
    wait_started = asyncio.Event()
    waiters = []
    real_wait = asyncio.wait

    async def observe_wait(tasks, **kwargs):
        waiters.extend(tasks)
        wait_started.set()
        return await real_wait(tasks, **kwargs)

    with mock.patch("posthog._async_consumer.asyncio.wait", side_effect=observe_wait):
        task = asyncio.create_task(
            consumer.run() if run_worker else consumer._get_or_flush(60)
        )
        try:
            await wait_started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            assert len(waiters) == 2
            assert all(waiter.cancelled() for waiter in waiters)
        finally:
            task.cancel()
            for waiter in waiters:
                waiter.cancel()
            await asyncio.gather(task, *waiters, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("queued", "flush"), [(True, False), (False, True), (False, False), (True, True)]
)
async def test_get_or_flush_preserves_results_and_cleans_up_waiters(queued, flush):
    consumer = make_consumer(retries=0)
    event = {"event": "test"}
    if queued:
        consumer.queue.put_nowait(event)
    if flush:
        consumer.request_flush()
    tasks_before = asyncio.all_tasks()

    result = await consumer._get_or_flush(60 if queued or flush else 0)

    assert result == (event if queued else None, flush and not queued)
    assert consumer._flush_event.is_set() == (queued and flush)
    assert not (asyncio.all_tasks() - tasks_before)
    if queued:
        consumer.queue.task_done()


def _queued(event: dict) -> _QueuedEvent:
    return _QueuedEvent(event, contextvars.copy_context())


def make_ai_consumer(queue: asyncio.Queue) -> _AsyncConsumer:
    return _AsyncConsumer(
        queue,
        "test-key",
        host="https://example.com",
        on_error=None,
        process_event=mock.AsyncMock(side_effect=lambda event, defaults: event),
        flush_at=1,
        flush_interval=0.5,
        retries=0,
        timeout=3,
        historical_migration=False,
        capture_compression=CaptureCompression.NONE,
        endpoint=_CAPTURE_AI_V1_PATH,
        size_limit=FixedEventLimit(2048),
    )


@pytest.mark.asyncio
async def test_oversize_ai_event_is_sent_without_content(caplog):
    queue: asyncio.Queue = asyncio.Queue()
    event = {
        "event": "$ai_generation",
        "properties": {"$ai_model": "gpt-x", "$ai_input": "secret prompt " * 500},
    }
    measured = len(json.dumps(event["properties"]).encode())
    await queue.put(_queued(event))

    with caplog.at_level(logging.WARNING, logger="posthog"):
        batch, _ = await make_ai_consumer(queue).next()

    properties = batch[0]["properties"]
    assert "$ai_input" not in properties
    assert properties["$ai_model"] == "gpt-x"
    assert properties["$ai_content_removal_reason"] == "event_too_large"
    assert properties["$ai_event_bytes_before_removal"] == measured
    assert "$ai_generation" in caplog.text
    assert "secret prompt" not in caplog.text


@pytest.mark.asyncio
async def test_ai_event_still_oversize_without_content_is_dropped(caplog):
    queue: asyncio.Queue = asyncio.Queue()
    await queue.put(
        _queued(
            {
                "event": "$ai_generation",
                "properties": {"$ai_input": "x", "other": "y" * 4096},
            }
        )
    )

    with caplog.at_level(logging.ERROR, logger="posthog"):
        batch, _ = await make_ai_consumer(queue).next()

    assert batch == []
    assert "exceeds the 2048 byte limit" in caplog.text


@pytest.mark.asyncio
async def test_next_marks_dequeued_items_done_on_cancellation():
    consumer = make_consumer(retries=0)
    consumer.flush_at = 10
    consumer.flush_interval = 60
    second_started = asyncio.Event()

    async def process_event(event, defaults):
        if event["event"] == "second":
            second_started.set()
            await asyncio.Event().wait()
        return event

    consumer.process_event = process_event
    await consumer.queue.put(_queued({"event": "first"}))
    await consumer.queue.put(_queued({"event": "second"}))

    task = asyncio.create_task(consumer.next())
    await asyncio.wait_for(second_started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert consumer.queue._unfinished_tasks == 0
    await asyncio.wait_for(consumer.queue.join(), timeout=0.2)


@pytest.mark.asyncio
async def test_next_marks_carryover_done_on_cancellation():
    consumer = make_consumer(retries=0)
    consumer.flush_at = 10
    consumer.flush_interval = 60
    fit_started = asyncio.Event()
    await consumer.queue.put(_queued({"event": "carried"}))
    # Simulate an event already dequeued and saved as carryover from the previous batch.
    queued = consumer.queue.get_nowait()
    consumer._carryover = (queued.event, 16, 16)

    async def block_fit(*args, **kwargs):
        fit_started.set()
        await asyncio.Event().wait()

    with mock.patch.object(consumer, "_fit_to_limit", side_effect=block_fit):
        task = asyncio.create_task(consumer.next())
        await fit_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert consumer._carryover is None
    assert consumer.queue._unfinished_tasks == 0
    await asyncio.wait_for(consumer.queue.join(), timeout=0.2)


@pytest.mark.asyncio
async def test_next_marks_item_done_when_cancelled_after_get():
    consumer = make_consumer(retries=0)
    consumer.flush_interval = 60
    await consumer.queue.put(_queued({"event": "ready"}))
    task = asyncio.create_task(consumer.next())

    async def wait_for_dequeue():
        while not consumer.queue.empty():
            await asyncio.sleep(0)

    await asyncio.wait_for(wait_for_dequeue(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert consumer.queue._unfinished_tasks == 0
    await asyncio.wait_for(consumer.queue.join(), timeout=0.2)


@pytest.mark.asyncio
async def test_run_marks_carryover_done_when_cancelled_during_upload():
    consumer = make_consumer(retries=0)
    consumer.flush_interval = 60
    upload_started = asyncio.Event()

    async def block_request(batch):
        upload_started.set()
        await asyncio.Event().wait()

    consumer.request = block_request
    await consumer.queue.put(_queued({"event": "first", "payload": "a" * 400}))
    await consumer.queue.put(_queued({"event": "second", "payload": "b" * 400}))
    with mock.patch("posthog._async_consumer.BATCH_SIZE_LIMIT", 600):
        task = asyncio.create_task(consumer.run())
        await asyncio.wait_for(upload_started.wait(), timeout=2)
        assert consumer._carryover is not None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert consumer._carryover is None
    assert consumer.queue._unfinished_tasks == 0
    await asyncio.wait_for(consumer.queue.join(), timeout=0.2)


@pytest.mark.asyncio
async def test_next_releases_pending_items_on_unexpected_error():
    consumer = make_consumer(retries=0)
    await consumer.queue.put(_queued({"event": "first"}))
    with mock.patch.object(consumer, "_fit_to_limit", side_effect=RuntimeError):
        with pytest.raises(RuntimeError):
            await consumer.next()
    assert consumer.queue._unfinished_tasks == 0
    await asyncio.wait_for(consumer.queue.join(), timeout=0.2)
