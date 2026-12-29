from __future__ import annotations

import asyncio
import contextvars
import logging
import subprocess
import sys
import threading
from datetime import date, datetime, timezone
from unittest import mock
from uuid import UUID

import pytest

from posthog import AsyncClient, AsyncPosthog, CaptureCompression
from posthog.capture_send import _CAPTURE_AI_V1_PATH, _CAPTURE_V1_PATH
from posthog._event_limit import (
    AI_MAX_EVENT_BYTES_CEILING,
    AI_STARTING_MAX_EVENT_BYTES,
)
from posthog.consumer import MAX_MSG_SIZE
from posthog.contexts import (
    identify_context,
    new_context,
    set_context_option,
    set_context_session,
    tag,
    set_capture_exception_code_variables_context,
    set_code_variables_detect_secrets_context,
    set_code_variables_ignore_patterns_context,
    set_code_variables_mask_patterns_context,
    set_code_variables_mask_url_credentials_context,
)
from posthog.request import APIError
from posthog.test.capture_helpers import patch_async_capture_send
from posthog.test.logging_helpers import assert_before_send_failure_logged


@pytest.mark.asyncio
async def test_debug_logging_does_not_leak_to_later_clients():
    debug_client = AsyncPosthog("test-key", send=False, debug=True)
    assert debug_client.log.level == logging.DEBUG
    await debug_client.shutdown()

    normal_client = AsyncPosthog("test-key", send=False)
    assert normal_client.log.level == logging.WARNING
    await normal_client.shutdown()


@pytest.mark.asyncio
async def test_async_posthog_is_the_customer_facing_async_client():
    client = AsyncPosthog("test-key", send=False)
    assert isinstance(client, AsyncClient)
    await client.shutdown()


@pytest.mark.asyncio
async def test_capture_is_a_synchronous_queue_write_and_flushes():
    batches = []

    async def send_batch(api_key, host, batch, **kwargs):
        batches.append(batch)

    with patch_async_capture_send(side_effect=send_batch):
        async with AsyncPosthog("test-key", flush_at=100, flush_interval=30) as client:
            event_uuid = client.capture(
                "async event",
                distinct_id="user-1",
                properties={"plan": "pro"},
            )
            assert UUID(event_uuid).version == 7
            await client.flush(timeout_seconds=1)

    assert len(batches) == 1
    event = batches[0][0]
    assert event["event"] == "async event"
    assert event["distinct_id"] == "user-1"
    assert event["properties"]["plan"] == "pro"
    assert event["properties"]["$lib"] == "posthog-python"
    assert event["properties"]["$geoip_disable"] is True
    assert event["properties"]["$is_server"] is True
    assert event["uuid"] == event_uuid


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "supplied, warnings",
    [("not-a-uuid-secret-1", 1), (123, 1), ("", 0), (None, 0)],
)
async def test_capture_replaces_unusable_uuid_and_warns_only_when_invalid(
    caplog, supplied, warnings
):
    client = AsyncPosthog("test-key", send=False)
    with caplog.at_level(logging.WARNING, logger="posthog"):
        event_uuid = client.capture("async event", distinct_id="user-1", uuid=supplied)
    await client.shutdown()

    assert UUID(event_uuid).version == 7
    logged = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(logged) == warnings
    assert all(r.levelname == "WARNING" for r in logged)
    assert all(str(supplied) not in r.getMessage() for r in logged)


@pytest.mark.asyncio
async def test_capture_replaces_non_datetime_and_before_send_invalid_timestamps(caplog):
    now = datetime(2026, 6, 27, 12, 30, tzinfo=timezone.utc)
    bodies = []

    def fake_post_v1(api_key, host, batch_body, **kwargs):
        bodies.append(batch_body)
        return mock.Mock(
            status_code=200, headers={}, json=lambda: {"results": {}}, text=""
        )

    def mutate_timestamp(event):
        if event["event"] == "hook_bad_ts":
            event["timestamp"] = date(2026, 6, 27)
        return event

    with (
        caplog.at_level(logging.WARNING, logger="posthog"),
        mock.patch("posthog.capture_send._post_v1", side_effect=fake_post_v1),
        mock.patch("posthog.async_client.datetime", wraps=datetime) as mock_ac_dt,
        mock.patch("posthog.capture_event.datetime", wraps=datetime) as mock_ce_dt,
    ):
        mock_ac_dt.now.return_value = now
        mock_ce_dt.now.return_value = now
        async with AsyncPosthog(
            "test-key", before_send=mutate_timestamp, flush_interval=30
        ) as client:
            uid1 = client.capture(
                "caller_bad_ts", distinct_id="user-1", timestamp=1782563400
            )
            uid2 = client.capture("hook_bad_ts", distinct_id="user-1")
            await client.flush(timeout_seconds=1)

    assert uid1 is not None and uid2 is not None
    events = [event for body in bodies for event in body["batch"]]
    assert [event["event"] for event in events] == ["caller_bad_ts", "hook_bad_ts"]
    assert all(
        event["timestamp"] == "2026-06-27T12:30:00.000000+00:00" for event in events
    )
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert all("Invalid timestamp" in msg for msg in warnings)
    assert all("1782563400" not in msg and "2026-06-27" not in msg for msg in warnings)


def test_capture_from_worker_thread_wakes_loop_bound_queue():
    script = r"""
import asyncio
import os
import threading
from unittest import mock
from posthog import AsyncPosthog
from posthog.test.capture_helpers import patch_async_capture_send

async def main():
    delivered = []

    async def send_batch(api_key, host, batch, **kwargs):
        delivered.extend(batch)

    with patch_async_capture_send(side_effect=send_batch):
        client = AsyncPosthog("test-key", flush_interval=30)
        client._ensure_workers_started(client._analytics_lane)
        while not client._analytics_lane.queue._getters:
            await asyncio.sleep(0)

        asyncio.get_running_loop().set_debug(True)
        capture_result = []
        capture_thread = threading.Thread(
            target=lambda: capture_result.append(
                client.capture("threaded event", distinct_id="user-1")
            ),
            daemon=True,
        )
        capture_thread.start()
        for _ in range(100):
            if not capture_thread.is_alive():
                break
            await asyncio.sleep(0.01)

        if capture_thread.is_alive():
            os._exit(2)
        if len(capture_result) != 1 or capture_result[0] is None:
            os._exit(3)

        await asyncio.wait_for(client.flush(), timeout=1)
        await client.shutdown()
        if [event["event"] for event in delivered] != ["threaded event"]:
            os._exit(4)

asyncio.run(main())
"""
    subprocess.run([sys.executable, "-c", script], check=True, timeout=5)


@pytest.mark.asyncio
@pytest.mark.parametrize("method_name", ["capture", "capture_ai"])
async def test_cross_thread_capture_rechecks_shutdown_before_queue_admission(
    method_name,
):
    client = AsyncPosthog("test-key", flush_interval=30)
    client._ensure_workers_started(client._analytics_lane)
    scheduled_callbacks = []
    capture_result = []

    with mock.patch.object(
        client._loop,
        "call_soon_threadsafe",
        side_effect=lambda callback: scheduled_callbacks.append(callback),
    ):
        capture_thread = threading.Thread(
            target=lambda: capture_result.append(
                getattr(client, method_name)("threaded event", distinct_id="user-1")
            ),
            daemon=True,
        )
        capture_thread.start()
        while not scheduled_callbacks:
            await asyncio.sleep(0)

        client._accepting = False
        scheduled_callbacks.pop()()
        capture_thread.join(timeout=1)

    assert capture_result == [None]
    assert client._ai_lane.worker_tasks == []
    assert client._pending_queue_items() == 0
    worker_tasks = client._all_worker_tasks()
    for task in worker_tasks:
        task.cancel()
    await asyncio.gather(*worker_tasks, return_exceptions=True)
    await client._close_transport()


@pytest.mark.asyncio
async def test_capture_runs_async_before_send_in_consumer():
    batches = []

    async def before_send(event):
        await asyncio.sleep(0)
        event["properties"]["from_before_send"] = True
        return event

    async def send_batch(api_key, host, batch, **kwargs):
        batches.append(batch)

    with patch_async_capture_send(side_effect=send_batch):
        async with AsyncPosthog(
            "test-key", before_send=before_send, flush_interval=30
        ) as client:
            event_uuid = client.capture("event", distinct_id="user-1")
            await client.flush(timeout_seconds=1)

    assert batches[0][0]["properties"]["from_before_send"] is True
    assert batches[0][0]["uuid"] == event_uuid


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", [123, 1.5, None, ["user"], {"id": "user"}])
async def test_capture_drops_an_event_whose_before_send_distinct_id_is_not_a_string(
    bad_id,
):
    batches = []

    def before_send(event):
        if event["event"] == "bad":
            event["distinct_id"] = bad_id
        return event

    async def send_batch(api_key, host, batch, **kwargs):
        batches.append(batch)

    with (
        patch_async_capture_send(side_effect=send_batch),
        mock.patch("posthog.utils._warned_reasons", set()),
        mock.patch.object(AsyncPosthog.log, "warning") as mock_warning,
    ):
        async with AsyncPosthog(
            "test-key", before_send=before_send, flush_interval=30
        ) as client:
            client.capture("bad", distinct_id="user")
            client.capture("good", distinct_id="user")
            assert await client.capture_immediate("bad", distinct_id="user") is None
            await client.flush(timeout_seconds=1)

    events = [event for batch in batches for event in batch]
    assert [(e["event"], e["distinct_id"]) for e in events] == [("good", "user")]
    mock_warning.assert_called_once()
    assert "distinct IDs must be strings" in mock_warning.call_args[0][0]
    assert repr(bad_id) not in repr(mock_warning.call_args)


@pytest.mark.asyncio
async def test_capture_drops_an_event_whose_distinct_id_holds_a_lone_surrogate():
    batches = []

    async def send_batch(api_key, host, batch, **kwargs):
        batches.append(batch)

    with (
        patch_async_capture_send(side_effect=send_batch),
        mock.patch("posthog.utils._warned_reasons", set()),
        mock.patch.object(AsyncPosthog.log, "warning") as mock_warning,
    ):
        async with AsyncPosthog("test-key", flush_interval=30) as client:
            client.capture("bad", distinct_id="user" + chr(0xD800))
            client.capture("good", distinct_id="user")
            await client.flush(timeout_seconds=1)

    events = [event for batch in batches for event in batch]
    assert [e["event"] for e in events] == ["good"]
    mock_warning.assert_called_once()
    assert "lone surrogate" in mock_warning.call_args[0][0]


@pytest.mark.asyncio
async def test_capture_preserves_context_for_each_buffered_event():
    request_id = contextvars.ContextVar("request_id")
    batches = []

    def before_send(event):
        event["properties"]["request_id"] = request_id.get()
        return event

    async def send_batch(api_key, host, batch, **kwargs):
        batches.append(batch)

    with patch_async_capture_send(side_effect=send_batch):
        client = AsyncPosthog("test-key", before_send=before_send, flush_interval=30)
        token = request_id.set("request-A")
        client.capture("event-A", distinct_id="user-1")
        request_id.reset(token)

        token = request_id.set("request-B")
        client.capture("event-B", distinct_id="user-1")
        request_id.reset(token)

        await client.flush(timeout_seconds=1)
        await client.shutdown()

    events = [event for batch in batches for event in batch]
    assert [event["properties"]["request_id"] for event in events] == [
        "request-A",
        "request-B",
    ]


@pytest.mark.asyncio
async def test_capture_offloads_synchronous_before_send():
    callback_thread = None

    def before_send(event):
        nonlocal callback_thread
        callback_thread = threading.get_ident()
        return event

    with patch_async_capture_send(new=mock.AsyncMock()):
        client = AsyncPosthog("test-key", before_send=before_send)
        result = await client.capture_immediate("event", distinct_id="user-1")
        await client.shutdown()

    assert result is not None
    assert callback_thread != threading.get_ident()


@pytest.mark.asyncio
async def test_capture_drops_event_when_before_send_raises(caplog):
    async def before_send(_event):
        raise RuntimeError("callback failed")

    with patch_async_capture_send(new=mock.AsyncMock()) as send_batch:
        async with AsyncPosthog(
            "test-key", before_send=before_send, flush_interval=0.01
        ) as client:
            with caplog.at_level(logging.DEBUG, logger="posthog"):
                accepted_uuid = client.capture("event", distinct_id="user-1")
                await client.flush(timeout_seconds=1)

    assert accepted_uuid is not None
    send_batch.assert_not_awaited()
    assert_before_send_failure_logged(caplog.records, "event", "RuntimeError")


@pytest.mark.asyncio
async def test_capture_drops_event_when_before_send_returns_non_dict(caplog):
    with patch_async_capture_send(new=mock.AsyncMock()) as send_batch:
        async with AsyncPosthog(
            "test-key", before_send=lambda _event: "invalid", flush_interval=0.01
        ) as client:
            with caplog.at_level(logging.ERROR, logger="posthog"):
                client.capture("event", distinct_id="user-1")
                await client.flush(timeout_seconds=1)

    send_batch.assert_not_awaited()
    assert [r.getMessage() for r in caplog.records] == [
        "[PostHog] before_send must return a dict or None, not str, dropping event event"
    ]


@pytest.mark.asyncio
async def test_capture_immediate_waits_for_delivery():
    delivered = asyncio.Event()

    async def send_batch(api_key, host, batch, **kwargs):
        assert batch[0]["event"] == "immediate event"
        delivered.set()

    with patch_async_capture_send(side_effect=send_batch):
        client = AsyncPosthog("test-key")
        event_uuid = await client.capture_immediate(
            "immediate event", distinct_id="user-1"
        )
        assert delivered.is_set()
        assert event_uuid is not None
        await client.shutdown()


@pytest.mark.asyncio
async def test_capture_immediate_supports_async_before_send():
    batches = []

    async def before_send(event):
        await asyncio.sleep(0)
        event["properties"]["processed"] = True
        return event

    async def send_batch(api_key, host, batch, **kwargs):
        batches.append(batch)

    with patch_async_capture_send(side_effect=send_batch):
        client = AsyncPosthog("test-key", before_send=before_send)
        result = await client.capture_immediate("event", distinct_id="user-1")
        await client.shutdown()

    assert result is not None
    assert batches[0][0]["properties"]["processed"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "client_kwargs", "payload_size", "sent"),
    [
        ("capture_immediate", {}, MAX_MSG_SIZE, False),
        ("capture_ai_immediate", {}, AI_STARTING_MAX_EVENT_BYTES - 1024, True),
        ("capture_ai_immediate", {}, AI_STARTING_MAX_EVENT_BYTES, False),
        ("capture_ai_immediate", {"capture_ai_max_event_bytes": 1024}, 2048, False),
    ],
)
async def test_capture_immediate_applies_its_lane_size_cap_after_before_send(
    method_name, client_kwargs, payload_size, sent
):
    def before_send(event):
        event["properties"]["user_input"] = "x" * payload_size
        return event

    with patch_async_capture_send(new=mock.AsyncMock()) as send_batch:
        client = AsyncPosthog("test-key", before_send=before_send, **client_kwargs)
        result = await getattr(client, method_name)("event", distinct_id="user-1")
        await client.shutdown()

    assert (result is not None) is sent
    assert send_batch.await_count == (1 if sent else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra", "sent"), [({}, True), ({"other": "y" * 4096}, False)]
)
async def test_capture_ai_immediate_strips_content_only_when_that_fits(extra, sent):
    def before_send(event):
        event["properties"]["$ai_input"] = "x" * 4096
        event["properties"].update(extra)
        return event

    with patch_async_capture_send(new=mock.AsyncMock()) as send_batch:
        client = AsyncPosthog(
            "test-key", before_send=before_send, capture_ai_max_event_bytes=2048
        )
        result = await client.capture_ai_immediate("event", distinct_id="user-1")
        await client.shutdown()

    assert (result is not None) is sent
    if sent:
        properties = send_batch.await_args.args[2][0]["properties"]
        assert "$ai_input" not in properties
        assert properties["$ai_content_removal_reason"] == "event_too_large"
    else:
        assert send_batch.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "path", "compression", "timeout"),
    [
        ("capture_immediate", _CAPTURE_V1_PATH, CaptureCompression.GZIP, 15),
        ("capture_ai_immediate", _CAPTURE_AI_V1_PATH, CaptureCompression.DEFLATE, 45),
    ],
)
async def test_capture_immediate_uses_its_lane_without_building_httpx_client(
    method_name, path, compression, timeout
):
    with (
        mock.patch(
            "posthog._async_consumer.async_send_v1_batch", new=mock.AsyncMock()
        ) as send_v1,
        mock.patch("posthog.async_client._build_client") as build_client,
    ):
        client = AsyncPosthog(
            "test-key",
            capture_compression=CaptureCompression.GZIP,
            capture_ai_compression=CaptureCompression.DEFLATE,
            capture_ai_timeout=45,
        )
        event_uuid = await getattr(client, method_name)(
            "$ai_generation", distinct_id="user-1"
        )
        await client.shutdown()

    assert event_uuid is not None
    build_client.assert_not_called()
    send_v1.assert_awaited_once()
    assert send_v1.await_args.kwargs["path"] == path
    assert send_v1.await_args.kwargs["compression"] == compression
    assert send_v1.await_args.kwargs["timeout"] == timeout
    assert send_v1.await_args.args[2][0]["uuid"] == event_uuid


@pytest.mark.asyncio
async def test_ai_events_queue_on_their_own_lane_and_flush_drains_both():
    sent: dict[str, list[str]] = {}

    async def send_batch(api_key, host, batch, **kwargs):
        sent.setdefault(kwargs["path"], []).extend(e["event"] for e in batch)

    with patch_async_capture_send(side_effect=send_batch):
        client = AsyncPosthog("test-key", flush_at=100, flush_interval=30)
        client.capture("pageview", distinct_id="user-1")
        assert client._ai_lane.worker_tasks == []
        client.capture_ai(
            "$ai_generation",
            distinct_id="user-1",
            properties={"$ai_input": "x" * AI_STARTING_MAX_EVENT_BYTES},
        )
        await client.flush(timeout_seconds=1)
        assert sent == {
            _CAPTURE_V1_PATH: ["pageview"],
            _CAPTURE_AI_V1_PATH: ["$ai_generation"],
        }

        client.capture_ai("$ai_span", distinct_id="user-1")
        await client.shutdown()

    assert sent[_CAPTURE_AI_V1_PATH] == ["$ai_generation", "$ai_span"]
    assert client._all_worker_tasks() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("event", [None, 123])
async def test_ai_capture_handles_a_non_string_event_name_like_capture(event):
    client = AsyncPosthog("test-key", send=False)
    try:
        expected = client.capture(event, distinct_id="user-1") is None
        assert (client.capture_ai(event, distinct_id="user-1") is None) is expected
        # The immediate paths process the event, so they drop the invalid name.
        assert await client.capture_immediate(event, distinct_id="user-1") is None
        assert await client.capture_ai_immediate(event, distinct_id="user-1") is None
    finally:
        await client.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("api_key", ["", " ", "phx_secret"])
async def test_missing_or_personal_api_key_disables_the_client(api_key):
    with mock.patch.object(AsyncPosthog.log, "error") as mock_error:
        client = AsyncPosthog(api_key, send=False)
    try:
        assert client.disabled
        assert client.capture("event", distinct_id="user-1") is None
        mock_error.assert_called_once()
        assert "secret" not in repr(mock_error.call_args)
    finally:
        await client.shutdown()


@pytest.mark.asyncio
async def test_send_false_accepts_without_starting_workers_or_transport():
    with mock.patch("posthog.async_client._build_client") as build_client:
        client = AsyncPosthog("test-key", send=False)
        assert client.capture("event", distinct_id="user-1") is not None
        assert await client.capture_immediate("event", distinct_id="user-1") is not None
        assert client._all_worker_tasks() == []
        await client.shutdown()
    build_client.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "method_kwargs", "expected_event"),
    [
        (
            "set",
            {"distinct_id": "user-1", "properties": {"email": "a@example.com"}},
            "$set",
        ),
        (
            "set_once",
            {"distinct_id": "user-1", "properties": {"first_seen": True}},
            "$set_once",
        ),
        (
            "alias",
            {"previous_id": "anon-1", "distinct_id": "user-1"},
            "$create_alias",
        ),
        (
            "group_identify",
            {"group_type": "company", "group_key": "company-1"},
            "$groupidentify",
        ),
    ],
)
async def test_identify_methods_enqueue_events(
    method_name, method_kwargs, expected_event
):
    batches = []

    async def send_batch(api_key, host, batch, **kwargs):
        batches.append(batch)

    with patch_async_capture_send(side_effect=send_batch):
        async with AsyncPosthog("test-key", flush_interval=30) as client:
            method = getattr(client, method_name)
            assert method(**method_kwargs) is not None
            await client.flush(timeout_seconds=1)

    assert batches[0][0]["event"] == expected_event


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "key"), [("set", "$set"), ("set_once", "$set_once")]
)
async def test_set_in_context_leaves_caller_properties_unchanged(method_name, key):
    batches = []

    async def send_batch(api_key, host, batch, **kwargs):
        batches.append(batch)

    properties = {"trait": "value"}
    with patch_async_capture_send(side_effect=send_batch):
        async with AsyncPosthog("test-key", flush_interval=30) as client:
            with new_context(fresh=True):
                tag("context_tag", "tag_value")
                getattr(client, method_name)(
                    distinct_id="user-1", properties=properties
                )
            await client.flush(timeout_seconds=1)

    assert properties == {"trait": "value"}
    assert batches[0][0][key] == {
        "context_tag": "tag_value",
        "trait": "value",
        "$context_tags": ["context_tag"],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "method_kwargs", "expected_distinct_id", "expected_session"),
    [
        (
            "group_identify",
            {"group_type": "company", "group_key": "acme-1"},
            "context-user",
            None,
        ),
        (
            "alias",
            {"previous_id": "anon-1", "distinct_id": "user-1"},
            "anon-1",
            "context-session",
        ),
    ],
)
async def test_identity_methods_take_context_values_by_the_context_rule(
    method_name, method_kwargs, expected_distinct_id, expected_session
):
    batches = []

    async def send_batch(api_key, host, batch, **kwargs):
        batches.append(batch)

    with patch_async_capture_send(side_effect=send_batch):
        async with AsyncPosthog("test-key", flush_interval=30) as client:
            with new_context(fresh=True):
                identify_context("context-user")
                set_context_session("context-session")
                tag("tenant", "acme")
                set_context_option("product_tour_id", "tour-1")
                assert getattr(client, method_name)(**method_kwargs) is not None
                assert client.alias("anon-2", None) is None
            await client.flush(timeout_seconds=1)

    msg = batches[0][0]
    assert msg["distinct_id"] == expected_distinct_id
    assert msg["properties"].get("$session_id") == expected_session
    assert msg["properties"]["tenant"] == "acme"
    assert msg["options"]["product_tour_id"] == "tour-1"


@pytest.mark.asyncio
async def test_capture_after_shutdown_is_dropped_without_restarting_workers():
    with mock.patch("posthog.async_client._build_client") as build_client:
        client = AsyncPosthog("test-key")
        await client.shutdown()
        assert client.capture("event", distinct_id="user-1") is None
        assert await client.capture_immediate("event", distinct_id="user-1") is None
        assert client._all_worker_tasks() == []
    build_client.assert_not_called()


@pytest.mark.asyncio
async def test_batch_size_overflow_event_is_sent_in_the_next_batch():
    batches = []

    async def send_batch(api_key, host, batch, **kwargs):
        batches.append(batch)

    with (
        mock.patch("posthog._async_consumer.BATCH_SIZE_LIMIT", 800),
        patch_async_capture_send(side_effect=send_batch),
    ):
        client = AsyncPosthog("test-key", flush_at=10, flush_interval=30)
        client.capture("first", distinct_id="user-1", properties={"value": "a" * 400})
        client.capture("second", distinct_id="user-1", properties={"value": "b" * 400})
        await client.flush(timeout_seconds=1)
        await client.shutdown()

    assert [[event["event"] for event in batch] for batch in batches] == [
        ["first"],
        ["second"],
    ]


@pytest.mark.asyncio
async def test_flush_wakes_each_worker_with_a_partial_batch():
    slow_callback_started = asyncio.Event()
    allow_slow_callback = asyncio.Event()
    delivered = []

    async def before_send(event):
        if event["event"] == "slow":
            slow_callback_started.set()
            await allow_slow_callback.wait()
        return event

    async def send_batch(api_key, host, batch, **kwargs):
        delivered.extend(batch)

    with patch_async_capture_send(side_effect=send_batch):
        client = AsyncPosthog(
            "test-key",
            thread=2,
            flush_at=100,
            flush_interval=30,
            before_send=before_send,
        )
        client.capture("slow", distinct_id="user-1")
        await slow_callback_started.wait()
        client.capture("fast", distinct_id="user-1")
        flush = asyncio.create_task(client.flush(timeout_seconds=1))
        await asyncio.sleep(0)
        allow_slow_callback.set()
        await flush
        await client.shutdown()

    assert sorted(event["event"] for event in delivered) == ["fast", "slow"]


@pytest.mark.asyncio
async def test_shutdown_waits_for_an_in_flight_batch_instead_of_cancelling_it():
    upload_started = asyncio.Event()
    allow_upload = asyncio.Event()
    delivered = []

    async def send_batch(api_key, host, batch, **kwargs):
        upload_started.set()
        await allow_upload.wait()
        delivered.extend(batch)

    with patch_async_capture_send(side_effect=send_batch):
        client = AsyncPosthog("test-key", flush_at=1)
        client.capture("event", distinct_id="user-1")
        await upload_started.wait()
        shutdown = asyncio.create_task(client.shutdown())
        await asyncio.sleep(0)
        assert not shutdown.done()
        allow_upload.set()
        await shutdown

    assert [event["event"] for event in delivered] == ["event"]


@pytest.mark.asyncio
async def test_shutdown_called_from_before_send_is_deferred_without_deadlock():
    callback_finished = asyncio.Event()
    client: AsyncPosthog | None = None

    async def before_send(event):
        assert client is not None
        await client.shutdown()
        callback_finished.set()
        return event

    with patch_async_capture_send(new=mock.AsyncMock()) as send_batch:
        client = AsyncPosthog("test-key", before_send=before_send, flush_at=1)
        client.capture("event", distinct_id="user-1")
        await asyncio.wait_for(callback_finished.wait(), timeout=1)

        async def wait_until_closed():
            while not client._closed:
                await asyncio.sleep(0)

        await asyncio.wait_for(wait_until_closed(), timeout=1)

    send_batch.assert_awaited_once()
    assert client.capture("after shutdown", distinct_id="user-1") is None


@pytest.mark.asyncio
async def test_external_shutdown_delivers_event_already_in_before_send():
    callback_started = asyncio.Event()
    allow_callback = asyncio.Event()
    delivered = []

    async def before_send(event):
        callback_started.set()
        await allow_callback.wait()
        return event

    async def send_batch(api_key, host, batch, **kwargs):
        delivered.extend(batch)

    with patch_async_capture_send(side_effect=send_batch):
        client = AsyncPosthog("test-key", before_send=before_send, flush_at=1)
        client.capture("event", distinct_id="user-1")
        await callback_started.wait()
        shutdown = asyncio.create_task(client.shutdown())
        await asyncio.sleep(0)
        allow_callback.set()
        await shutdown

    assert [event["event"] for event in delivered] == ["event"]


@pytest.mark.asyncio
async def test_shutdown_returns_when_all_workers_exited_with_queued_work():
    client = AsyncPosthog("test-key", flush_interval=30)
    client._ensure_workers_started(client._analytics_lane)
    for task in client._analytics_lane.worker_tasks:
        task.cancel()
    await asyncio.gather(*client._analytics_lane.worker_tasks, return_exceptions=True)

    assert client.capture("undrainable event", distinct_id="user-1") is not None
    try:
        await asyncio.wait_for(client.shutdown(), timeout=0.1)
    finally:
        if client._http_client is not None:
            await client._http_client.aclose()


@pytest.mark.asyncio
async def test_shutdown_waits_for_immediate_operation_not_its_long_lived_caller():
    upload_started = asyncio.Event()
    allow_upload = asyncio.Event()
    shutdown_task = None

    async def send_batch(api_key, host, batch, **kwargs):
        upload_started.set()
        await allow_upload.wait()

    async def capture_then_await_shutdown(client):
        result = await client.capture_immediate("event", distinct_id="user-1")
        assert result is not None
        assert shutdown_task is not None
        await shutdown_task

    with patch_async_capture_send(side_effect=send_batch):
        client = AsyncPosthog("test-key")
        caller = asyncio.create_task(capture_then_await_shutdown(client))
        await upload_started.wait()
        shutdown_task = asyncio.create_task(client.shutdown())
        allow_upload.set()
        await asyncio.wait_for(caller, timeout=1)


@pytest.mark.asyncio
async def test_shutdown_waits_for_in_flight_immediate_capture():
    upload_started = asyncio.Event()
    allow_upload = asyncio.Event()

    async def send_batch(api_key, host, batch, **kwargs):
        upload_started.set()
        await allow_upload.wait()

    with patch_async_capture_send(side_effect=send_batch):
        client = AsyncPosthog("test-key")
        capture = asyncio.create_task(
            client.capture_immediate("event", distinct_id="user-1")
        )
        await upload_started.wait()
        shutdown = asyncio.create_task(client.shutdown())
        await asyncio.sleep(0)
        assert not shutdown.done()
        allow_upload.set()
        assert await capture is not None
        await shutdown


@pytest.mark.asyncio
async def test_reuses_and_closes_instance_owned_http_client():
    http_client = mock.Mock()
    http_client.aclose = mock.AsyncMock()

    with (
        mock.patch(
            "posthog.async_client._build_client", return_value=http_client
        ) as build,
        mock.patch(
            "posthog.async_client._async_flags",
            new=mock.AsyncMock(return_value={"flags": {}}),
        ) as flags,
    ):
        client = AsyncPosthog("test-key")
        await client._get_flags_decision("user-1")
        await client._get_flags_decision("user-2")
        await client.shutdown()

    build.assert_called_once_with(client.host)
    assert [call.kwargs["client"] for call in flags.await_args_list] == [
        http_client,
        http_client,
    ]
    http_client.aclose.assert_awaited_once_with()


def test_capture_before_loop_starts_is_flushed_when_loop_runs():
    batches = []
    client = AsyncPosthog("test-key", flush_interval=30)
    assert client.capture("event", distinct_id="user-1") is not None

    async def send_batch(api_key, host, batch, **kwargs):
        batches.append(batch)

    async def flush_and_close():
        with patch_async_capture_send(side_effect=send_batch):
            await client.shutdown()

    asyncio.run(flush_and_close())
    assert batches[0][0]["event"] == "event"


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("flush_at", 0),
        ("flush_interval", 0),
        ("capture_ai_max_queue_size", 0),
        ("capture_ai_timeout", 0),
        ("capture_ai_max_event_bytes", AI_MAX_EVENT_BYTES_CEILING + 1),
    ],
)
def test_rejects_invalid_batch_settings(option, value):
    with pytest.raises(ValueError, match=option):
        AsyncPosthog("test-key", **{option: value})


@pytest.mark.asyncio
async def test_capture_exception_never_raises_in_debug_mode():
    client = AsyncPosthog("test-key", send=False, debug=True)
    with mock.patch.object(client, "capture", side_effect=RuntimeError("broken")):
        assert client.capture_exception(ValueError("boom")) is None
    await client.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("level", "expected"), [(None, "error"), ("warning", "warning")]
)
async def test_capture_exception_sets_level_and_ignores_reserved_properties(
    level, expected
):
    client = AsyncPosthog("test-key", send=False)
    with mock.patch.object(client, "capture", return_value="uuid") as capture:
        client.capture_exception(
            ValueError("boom"),
            level=level,
            properties={
                "$exception_list": [],
                "$exception_level": "fatal",
                "plan": "pro",
            },
        )

    properties = capture.call_args.kwargs["properties"]
    assert properties["$exception_list"][0]["type"] == "ValueError"
    assert properties["$exception_level"] == expected
    assert properties["plan"] == "pro"
    await client.shutdown()


@pytest.mark.asyncio
async def test_capture_exception_uses_context_code_variable_settings():
    client = AsyncPosthog(
        "test-key",
        send=False,
        capture_exception_code_variables=False,
    )
    with (
        new_context(),
        mock.patch(
            "posthog.async_client.try_attach_code_variables_to_frames"
        ) as attach,
    ):
        set_capture_exception_code_variables_context(True)
        set_code_variables_mask_patterns_context(["mask-me"])
        set_code_variables_ignore_patterns_context(["ignore-me"])
        set_code_variables_mask_url_credentials_context(False)
        set_code_variables_detect_secrets_context(False)
        try:
            raise ValueError("boom")
        except ValueError as error:
            assert client.capture_exception(error, distinct_id="user-1") is not None

    attach.assert_called_once()
    assert attach.call_args.kwargs == {
        "mask_patterns": ["mask-me"],
        "ignore_patterns": ["ignore-me"],
        "mask_url_credentials": False,
        "detect_secrets": False,
    }
    await client.shutdown()


@pytest.mark.asyncio
async def test_queued_payload_is_not_written_to_debug_logs(caplog):
    caplog.set_level(logging.DEBUG, logger="posthog")
    with patch_async_capture_send(new=mock.AsyncMock()):
        async with AsyncPosthog("test-key", flush_interval=30) as client:
            client.capture(
                "event",
                distinct_id="user-1",
                properties={"password": "super-secret"},
            )
            await client.flush(timeout_seconds=1)

    assert "super-secret" not in caplog.text
    assert "test-key" not in caplog.text


@pytest.mark.asyncio
async def test_capture_immediate_offloads_synchronous_on_error():
    callback_thread = None

    def on_error(error, batch):
        nonlocal callback_thread
        callback_thread = threading.get_ident()

    with patch_async_capture_send(
        side_effect=APIError(400, "failed"),
    ):
        client = AsyncPosthog("test-key", on_error=on_error, max_retries=0)
        result = await client.capture_immediate("event", distinct_id="user-1")
        await client.shutdown()

    assert result is None
    assert callback_thread != threading.get_ident()


@pytest.mark.asyncio
@pytest.mark.parametrize("immediate", [False, True])
async def test_capture_failure_inside_on_error_logs_instead_of_recursing(
    caplog, immediate
):
    calls = []
    client: AsyncPosthog

    async def on_error(error, batch):
        calls.append(batch[0]["event"])
        await client.capture_immediate("from_callback", distinct_id="user-1")

    with patch_async_capture_send(side_effect=APIError(503, "unavailable")):
        client = AsyncPosthog("test-key", on_error=on_error, flush_at=1, max_retries=0)
        if immediate:
            await client.capture_immediate("event", distinct_id="user-1")
        else:
            client.capture("event", distinct_id="user-1")
            await client.flush(timeout_seconds=1)
        await client.shutdown()

    assert calls == ["event"]
    assert (
        "1 event(s) not persisted by /i/v1/analytics/events: APIError (status=503)"
        in caplog.text
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "path"),
    [
        ("capture", _CAPTURE_V1_PATH),
        ("capture_immediate", _CAPTURE_V1_PATH),
        ("capture_ai", _CAPTURE_AI_V1_PATH),
        ("capture_ai_immediate", _CAPTURE_AI_V1_PATH),
    ],
)
async def test_failed_capture_logs_one_loss_line_without_response_detail(
    caplog, method_name, path
):
    caplog.set_level(logging.DEBUG, logger="posthog")
    server_error = APIError(400, "password=server-secret")

    with patch_async_capture_send(side_effect=server_error):
        client = AsyncPosthog("test-key", flush_at=1, max_retries=0)
        result = getattr(client, method_name)("$ai_generation", distinct_id="user-1")
        if method_name.endswith("_immediate"):
            await result
        await client.flush(timeout_seconds=1)
        await client.shutdown()

    assert "server-secret" not in caplog.text
    loss_lines = [
        r.getMessage()
        for r in caplog.records
        if "event(s) not persisted by" in r.getMessage()
    ]
    assert loss_lines == [
        f"[PostHog] 1 event(s) not persisted by {path}: APIError (status=400)"
    ]


@pytest.mark.asyncio
async def test_flush_timeout_reports_unfinished_items(caplog):
    upload_started = asyncio.Event()
    allow_upload = asyncio.Event()

    async def send_batch(api_key, host, batch, **kwargs):
        upload_started.set()
        await allow_upload.wait()

    with patch_async_capture_send(side_effect=send_batch):
        client = AsyncPosthog("test-key", flush_at=1)
        client.capture("event", distinct_id="user-1")
        await upload_started.wait()
        await client.flush(timeout_seconds=0.01)
        assert "items pending" in caplog.text
        allow_upload.set()
        await client.shutdown()


@pytest.mark.asyncio
async def test_shutdown_after_before_send_cancels_one_worker():
    cancelled = asyncio.Event()

    async def before_send(event):
        cancelled.set()
        raise asyncio.CancelledError

    client = AsyncPosthog(
        "test-key", thread=2, before_send=before_send, flush_interval=30
    )
    client.capture("cancelled", distinct_id="user-1")
    try:
        await asyncio.wait_for(cancelled.wait(), timeout=2)
        await asyncio.wait_for(client.shutdown(), timeout=2)
    finally:
        await asyncio.wait_for(client.shutdown(), timeout=2)
