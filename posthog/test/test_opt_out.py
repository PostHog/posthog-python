"""Runtime consent: `opt_out_capturing()` blocks capture until `opt_in_capturing()`."""

from unittest import mock

import pytest

from posthog import AsyncPosthog
from posthog.client import Client
from posthog.test.capture_helpers import (
    patch_async_capture_send,
    patch_capture_send,
    sent_events,
)
from posthog.test.test_utils import FAKE_TEST_API_KEY


def _sync_client(**kwargs) -> Client:
    return Client(FAKE_TEST_API_KEY, sync_mode=True, **kwargs)


def test_opt_out_drops_capture_without_sending():
    client = _sync_client()
    with patch_capture_send("client") as send:
        client.opt_out_capturing()
        assert client.is_opted_out() is True
        assert client.capture("Ignored Event", distinct_id="distinct_id") is None
        assert client.queue.empty()
        send.assert_not_called()


def test_opt_out_drops_every_shared_path_event():
    client = _sync_client()
    with patch_capture_send("client") as send:
        client.opt_out_capturing()
        assert client.set(distinct_id="distinct_id", properties={"plan": "pro"}) is None
        assert (
            client.set_once(distinct_id="distinct_id", properties={"plan": "pro"})
            is None
        )
        assert client.alias("previous_id", "distinct_id") is None
        assert client.group_identify("company", "acme") is None
        assert client.capture_exception(ValueError("nope"), distinct_id="id") is None
        assert client.capture_ai("$ai_generation", distinct_id="distinct_id") is None
        send.assert_not_called()


def test_opt_in_restores_capture():
    client = _sync_client()
    with patch_capture_send("client") as send:
        client.opt_out_capturing()
        client.opt_in_capturing()
        assert client.is_opted_out() is False
        assert client.capture("Allowed Event", distinct_id="distinct_id") is not None
        assert [event["event"] for event in sent_events(send)] == ["Allowed Event"]


def test_repeated_calls_in_the_same_state_are_no_ops():
    client = _sync_client()
    client.opt_out_capturing()
    client.opt_out_capturing()
    assert client.is_opted_out() is True
    client.opt_in_capturing()
    client.opt_in_capturing()
    assert client.is_opted_out() is False


def test_capture_is_allowed_by_default():
    assert _sync_client().is_opted_out() is False


def test_disabled_client_is_not_reported_as_opted_out():
    assert _sync_client(disabled=True).is_opted_out() is False


def test_events_queued_before_opt_out_are_still_delivered():
    client = Client(FAKE_TEST_API_KEY, flush_at=100, flush_interval=30)
    with patch_capture_send("consumer") as send:
        client.capture("Queued Event", distinct_id="distinct_id")
        client.opt_out_capturing()
        assert client.capture("Dropped Event", distinct_id="distinct_id") is None
        client.flush()
        assert [event["event"] for event in sent_events(send)] == ["Queued Event"]
    client.shutdown()


@mock.patch("posthog.client.flags")
def test_flag_evaluation_still_works_while_opted_out(patch_flags):
    patch_flags.return_value = {"featureFlags": {"beta-feature": "random-variant"}}
    client = _sync_client()
    with patch_capture_send("client") as send:
        client.opt_out_capturing()
        flags = client.evaluate_flags(distinct_id="distinct_id")

        assert flags.get_flag("beta-feature") == "random-variant"
        patch_flags.assert_called_once()
        # The $feature_flag_called event is a capture, so opt-out drops it.
        send.assert_not_called()


@pytest.mark.asyncio
async def test_async_opt_out_drops_capture_without_sending():
    batches = []

    async def send_batch(api_key, host, batch, **kwargs):
        batches.append(batch)

    with patch_async_capture_send(side_effect=send_batch):
        async with AsyncPosthog("test-key", flush_at=100, flush_interval=30) as client:
            client.opt_out_capturing()
            assert client.is_opted_out() is True
            assert client.capture("Ignored Event", distinct_id="distinct_id") is None
            await client.flush()
            assert batches == []

            client.opt_in_capturing()
            assert client.capture("Allowed Event", distinct_id="distinct_id")
            await client.flush()

    assert [event["event"] for batch in batches for event in batch] == ["Allowed Event"]
