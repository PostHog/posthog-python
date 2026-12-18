"""Tests for the public ``Client.last_successful_flag_poll`` accessor."""

import unittest
from datetime import datetime, timezone
from unittest import mock

from posthog.client import Client
from posthog.request import APIError, GetResponse
from posthog.test.test_utils import FAKE_TEST_API_KEY

# A value from before any real poll, used to show a poll left the accessor alone.
UNTOUCHED = datetime(2000, 1, 1, tzinfo=timezone.utc)


def _definitions(*flags):
    return {"flags": list(flags), "group_type_mapping": {}, "cohorts": {}}


FLAG = {"key": "beta-ui", "id": 1, "active": True, "filters": {}}


class TestLastSuccessfulFlagPoll(unittest.TestCase):
    def _client(self, **kwargs):
        client = Client(
            FAKE_TEST_API_KEY,
            # A key no other test uses, so a poller leaked by another module never
            # matches it.
            secret_key="test-last-successful-flag-poll",
            enable_local_evaluation=False,
            send=False,
            **kwargs,
        )
        self.addCleanup(client.shutdown)
        return client

    @staticmethod
    def _poll(client, response=None, error=None):
        with mock.patch("posthog.client.get", return_value=response, side_effect=error):
            client._load_feature_flags()

    def _poll_and_assert_untouched(self, client, **kwargs):
        client._last_successful_flag_poll = UNTOUCHED
        self._poll(client, **kwargs)
        self.assertEqual(client.last_successful_flag_poll, UNTOUCHED)

    def test_none_before_the_first_poll(self):
        client = self._client()

        # Reading it before the first load must not raise.
        self.assertIsNone(client.last_successful_flag_poll)

    def test_read_only(self):
        client = self._client()

        with self.assertRaises(AttributeError):
            client.last_successful_flag_poll = datetime.now(tz=timezone.utc)

    def test_applied_definitions_move_it(self):
        client = self._client()

        self._poll(
            client,
            GetResponse(data=_definitions(FLAG), etag="etag-1", not_modified=False),
        )

        polled = client.last_successful_flag_poll
        self.assertIsNotNone(polled)
        self.assertEqual(polled.tzinfo, timezone.utc)
        self.assertGreater(polled, UNTOUCHED)

    def test_matching_304_moves_it(self):
        client = self._client()
        self._poll(
            client,
            GetResponse(data=_definitions(FLAG), etag="etag-1", not_modified=False),
        )
        client._last_successful_flag_poll = UNTOUCHED

        self._poll(client, GetResponse(data=None, etag="etag-1", not_modified=True))

        self.assertGreater(client.last_successful_flag_poll, UNTOUCHED)

    def test_304_for_another_etag_does_not_move_it(self):
        client = self._client()
        self._poll(
            client,
            GetResponse(data=_definitions(FLAG), etag="etag-1", not_modified=False),
        )

        def respond(*args, **kwargs):
            # Another response installs different definitions while this one is in
            # flight, so its 304 no longer describes what is loaded.
            client._flags_etag = "etag-2"
            return GetResponse(data=None, etag="etag-1", not_modified=True)

        client._last_successful_flag_poll = UNTOUCHED
        with mock.patch("posthog.client.get", side_effect=respond):
            client._load_feature_flags()

        self.assertEqual(client.last_successful_flag_poll, UNTOUCHED)

    def test_ignored_stale_response_does_not_move_it(self):
        client = self._client()
        self._poll(
            client,
            GetResponse(data=_definitions(FLAG), etag="etag-1", not_modified=False),
        )
        # Pretend a newer response was already published, so the next one is stale.
        client._flag_definition_published_generation = (
            client._flag_definition_fetch_generation + 1
        )

        self._poll_and_assert_untouched(
            client,
            response=GetResponse(
                data=_definitions(FLAG), etag="etag-2", not_modified=False
            ),
        )

    def test_empty_non_304_body_does_not_move_it(self):
        client = self._client()

        self._poll_and_assert_untouched(
            client,
            response=GetResponse(data=None, etag=None, not_modified=False),
        )

    def test_api_error_does_not_move_it(self):
        client = self._client()

        self._poll_and_assert_untouched(
            client, error=APIError(status=500, message="server error")
        )

    def test_quota_limit_does_not_move_it(self):
        client = self._client()

        self._poll_and_assert_untouched(
            client, error=APIError(status=402, message="quota limited")
        )

    def test_unauthorized_does_not_move_it(self):
        client = self._client()

        self._poll_and_assert_untouched(
            client, error=APIError(status=401, message="invalid key")
        )

    def test_network_error_does_not_move_it(self):
        client = self._client()

        self._poll_and_assert_untouched(client, error=Exception("connection reset"))

    def test_missing_secret_key_does_not_move_it(self):
        client = self._client()
        client.personal_api_key = None

        with mock.patch("posthog.client.get") as patched_get:
            client._load_feature_flags()

        patched_get.assert_not_called()
        self.assertIsNone(client.last_successful_flag_poll)

    def test_definitions_from_the_cache_provider_do_not_move_it(self):
        provider = mock.Mock()
        provider.should_fetch_flag_definitions.return_value = False
        provider.get_flag_definitions.return_value = _definitions(FLAG)
        client = self._client(flag_definition_cache_provider=provider)

        with mock.patch("posthog.client.get") as patched_get:
            client._load_feature_flags()

        patched_get.assert_not_called()
        # The cached definitions were installed; a cache read is not a poll.
        self.assertEqual(client.feature_flags, [FLAG])
        self.assertIsNone(client.last_successful_flag_poll)

    def test_a_failed_poll_keeps_the_previous_value(self):
        client = self._client()
        self._poll(
            client,
            GetResponse(data=_definitions(FLAG), etag="etag-1", not_modified=False),
        )
        first = client.last_successful_flag_poll

        self._poll(client, error=APIError(status=500, message="server error"))

        self.assertEqual(client.last_successful_flag_poll, first)

    def test_a_later_success_moves_it_forward(self):
        client = self._client()
        self._poll(
            client,
            GetResponse(data=_definitions(FLAG), etag="etag-1", not_modified=False),
        )
        first = client.last_successful_flag_poll
        self._poll(client, error=APIError(status=500, message="server error"))

        self._poll(
            client,
            GetResponse(
                data=_definitions({**FLAG, "id": 2}),
                etag="etag-2",
                not_modified=False,
            ),
        )

        self.assertGreaterEqual(client.last_successful_flag_poll, first)
