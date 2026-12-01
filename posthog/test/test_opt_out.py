"""Tests for the runtime opt-out consent switch.

The capture contract requires capture to be dropped silently, with no network
request, while the process is opted out. ``disabled`` is a construction-time
kill switch; ``opt_out_capturing()`` is the runtime counterpart that callers can
flip after the client exists.
"""

import unittest
from unittest import mock

import pytest

import posthog
from posthog import AsyncPosthog
from posthog.client import Client
from posthog.test.capture_helpers import (
    patch_async_capture_send,
    record_sync_capture_sends,
)
from posthog.test.test_utils import FAKE_TEST_API_KEY


def _flags_response():
    return {
        "flags": {
            "beta-feature": {
                "key": "beta-feature",
                "enabled": True,
                "variant": None,
                "reason": {"description": "Matched condition set 1"},
                "metadata": {"id": 23, "version": 42, "payload": "300"},
            },
        },
        "requestId": "req-1",
    }


class TestOptOut(unittest.TestCase):
    def _make_client(self, **kwargs):
        captured = record_sync_capture_sends(self)
        client = Client(FAKE_TEST_API_KEY, sync_mode=True, **kwargs)
        return client, captured

    def test_is_opted_out_defaults_to_false(self):
        client, _ = self._make_client()
        self.assertFalse(client.is_opted_out())

    def test_is_opted_out_reflects_the_last_transition(self):
        client, _ = self._make_client()

        client.opt_out_capturing()
        self.assertTrue(client.is_opted_out())

        client.opt_in_capturing()
        self.assertFalse(client.is_opted_out())

    def test_capture_is_dropped_while_opted_out(self):
        client, captured = self._make_client()
        client.opt_out_capturing()

        msg_uuid = client.capture("Ignored Event", distinct_id="distinct_id")

        self.assertIsNone(msg_uuid)
        self.assertEqual(captured, [])

    def test_every_capture_entry_point_is_dropped_while_opted_out(self):
        client, captured = self._make_client()
        client.opt_out_capturing()

        self.assertIsNone(client.capture("Ignored Event", distinct_id="d"))
        self.assertIsNone(client.capture_ai("$ai_generation", distinct_id="d"))
        self.assertIsNone(client.set(distinct_id="d", properties={"a": 1}))
        self.assertIsNone(client.set_once(distinct_id="d", properties={"a": 1}))
        self.assertIsNone(
            client.group_identify("company", "id:5", properties={"name": "x"})
        )
        self.assertIsNone(client.alias("previous", "distinct_id"))
        self.assertIsNone(client.capture_exception(ValueError("boom"), distinct_id="d"))

        self.assertEqual(captured, [])

    def test_opt_in_re_enables_capture(self):
        client, captured = self._make_client()
        client.opt_out_capturing()
        client.capture("Ignored Event", distinct_id="distinct_id")

        client.opt_in_capturing()
        msg_uuid = client.capture("Captured Event", distinct_id="distinct_id")

        self.assertIsNotNone(msg_uuid)
        self.assertEqual([event["event"] for event in captured], ["Captured Event"])

    def test_opt_in_does_not_re_enable_a_disabled_client(self):
        client, captured = self._make_client(disabled=True)

        client.opt_out_capturing()
        client.opt_in_capturing()

        self.assertIsNone(client.capture("Ignored Event", distinct_id="d"))
        self.assertEqual(captured, [])

    @mock.patch("posthog.client.flags")
    def test_flag_evaluation_still_works_while_opted_out(self, patch_flags):
        patch_flags.return_value = _flags_response()
        client, captured = self._make_client()
        client.opt_out_capturing()

        flags = client.evaluate_flags("distinct_id")
        self.assertTrue(flags.get_flag("beta-feature"))
        patch_flags.assert_called()
        # Only the analytics event the evaluation would have sent is dropped.
        self.assertEqual(captured, [])

        client.opt_in_capturing()
        client.evaluate_flags("other-distinct-id").get_flag("beta-feature")
        self.assertEqual(
            [event["event"] for event in captured], ["$feature_flag_called"]
        )

    def test_module_level_opt_out_gates_the_global_client(self):
        captured = record_sync_capture_sends(self)
        posthog.api_key = FAKE_TEST_API_KEY
        posthog.sync_mode = True
        posthog.setup()
        self.addCleanup(posthog.opt_in_capturing)

        self.assertFalse(posthog.is_opted_out())

        posthog.opt_out_capturing()
        self.assertTrue(posthog.is_opted_out())
        self.assertIsNone(posthog.capture("Ignored Event", distinct_id="d"))
        self.assertEqual(captured, [])

        posthog.opt_in_capturing()
        self.assertFalse(posthog.is_opted_out())
        self.assertIsNotNone(posthog.capture("Captured Event", distinct_id="d"))
        self.assertEqual([event["event"] for event in captured], ["Captured Event"])


@pytest.mark.asyncio
async def test_async_client_drops_capture_while_opted_out():
    with patch_async_capture_send() as send_mock:
        client = AsyncPosthog(FAKE_TEST_API_KEY)
        assert client.is_opted_out() is False

        client.opt_out_capturing()
        assert client.is_opted_out() is True
        assert client.capture("Ignored Event", distinct_id="d") is None
        await client.flush()
        send_mock.assert_not_called()

        client.opt_in_capturing()
        assert client.is_opted_out() is False
        assert client.capture("Captured Event", distinct_id="d") is not None
        await client.shutdown()

    send_mock.assert_called()
