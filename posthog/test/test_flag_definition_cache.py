"""
Tests for FlagDefinitionCacheProvider functionality.

These tests follow the patterns from the TypeScript implementation in posthog-js/packages/node.
"""

import asyncio
import inspect
import threading
import time
import unittest
from datetime import timedelta
from typing import Optional
from unittest import mock

from posthog.client import Client
from posthog.poller import Poller
from posthog.flag_definition_cache import (
    FlagDefinitionCacheData,
    FlagDefinitionCacheProvider,
)
from posthog.request import GetResponse
from posthog.test.test_utils import FAKE_TEST_API_KEY
from posthog.test.capture_helpers import patch_capture_send


class MockCacheProvider:
    """A mock implementation of FlagDefinitionCacheProvider for testing."""

    def __init__(self):
        self.stored_data: Optional[FlagDefinitionCacheData] = None
        self.should_fetch_return_value = True
        self.get_call_count = 0
        self.should_fetch_call_count = 0
        self.on_received_call_count = 0
        self.shutdown_call_count = 0
        self.should_fetch_error: Optional[Exception] = None
        self.get_error: Optional[Exception] = None
        self.on_received_error: Optional[Exception] = None
        self.shutdown_error: Optional[Exception] = None

    def get_flag_definitions(self) -> Optional[FlagDefinitionCacheData]:
        self.get_call_count += 1
        if self.get_error:
            raise self.get_error
        return self.stored_data

    def should_fetch_flag_definitions(self) -> bool:
        self.should_fetch_call_count += 1
        if self.should_fetch_error:
            raise self.should_fetch_error
        return self.should_fetch_return_value

    def on_flag_definitions_received(self, data: FlagDefinitionCacheData) -> None:
        self.on_received_call_count += 1
        if self.on_received_error:
            raise self.on_received_error
        self.stored_data = data

    def shutdown(self) -> None:
        self.shutdown_call_count += 1
        if self.shutdown_error:
            raise self.shutdown_error


class AsyncMockCacheProvider(MockCacheProvider):
    """An async implementation of FlagDefinitionCacheProvider for testing."""

    def __init__(self):
        super().__init__()
        self.loop_ids = []
        self.thread_ids = []

    async def _record_async_call(self):
        self.loop_ids.append(id(asyncio.get_running_loop()))
        self.thread_ids.append(threading.get_ident())
        await asyncio.sleep(0)

    async def get_flag_definitions(self) -> Optional[FlagDefinitionCacheData]:
        await self._record_async_call()
        return super().get_flag_definitions()

    async def should_fetch_flag_definitions(self) -> bool:
        await self._record_async_call()
        return super().should_fetch_flag_definitions()

    async def on_flag_definitions_received(self, data: FlagDefinitionCacheData) -> None:
        await self._record_async_call()
        super().on_flag_definitions_received(data)

    async def shutdown(self) -> None:
        await self._record_async_call()
        super().shutdown()


class TestFlagDefinitionCacheProvider(unittest.TestCase):
    """Tests for the FlagDefinitionCacheProvider protocol."""

    @classmethod
    def setUpClass(cls):
        # Prevent real HTTP requests
        cls.client_post_patcher = patch_capture_send("client")
        cls.consumer_post_patcher = patch_capture_send("consumer")
        cls.client_post_patcher.start()
        cls.consumer_post_patcher.start()

    @classmethod
    def tearDownClass(cls):
        cls.client_post_patcher.stop()
        cls.consumer_post_patcher.stop()

    def setUp(self):
        self.cache_provider = MockCacheProvider()
        self.sample_flags_data: FlagDefinitionCacheData = {
            "flags": [
                {"key": "test-flag", "active": True, "filters": {}},
                {"key": "another-flag", "active": False, "filters": {}},
            ],
            "group_type_mapping": {"0": "company", "1": "project"},
            "cohorts": {"1": {"properties": []}},
        }

    def tearDown(self):
        # Ensure client cleanup
        pass

    def _create_client_with_cache(self) -> Client:
        """Create a client with the mock cache provider."""
        return Client(
            FAKE_TEST_API_KEY,
            secret_key="test-personal-key",
            flag_definition_cache_provider=self.cache_provider,
            sync_mode=True,
            enable_local_evaluation=False,  # Disable poller for tests
        )


class TestCacheInitialization(TestFlagDefinitionCacheProvider):
    """Tests for cache initialization behavior."""

    @mock.patch("posthog.client.get")
    def test_uses_cached_data_when_should_fetch_returns_false(self, mock_get):
        """When should_fetch returns False and cache has data, use cached data."""
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = self.sample_flags_data

        client = self._create_client_with_cache()
        client._load_feature_flags()

        # Should not call API
        mock_get.assert_not_called()

        # Should have called cache methods
        self.assertEqual(self.cache_provider.should_fetch_call_count, 1)
        self.assertEqual(self.cache_provider.get_call_count, 1)

        # Flags should be loaded from cache
        self.assertEqual(len(client.feature_flags), 2)
        self.assertEqual(client.feature_flags[0]["key"], "test-flag")

        client.join()

    @mock.patch("posthog.client.get")
    def test_fetches_from_api_when_should_fetch_returns_true(self, mock_get):
        """When should_fetch returns True, fetch from API."""
        self.cache_provider.should_fetch_return_value = True

        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        client._load_feature_flags()

        # Should call API
        mock_get.assert_called_once()

        # Should have called should_fetch but not get
        self.assertEqual(self.cache_provider.should_fetch_call_count, 1)
        self.assertEqual(self.cache_provider.get_call_count, 0)

        # Should have called on_received to store in cache
        self.assertEqual(self.cache_provider.on_received_call_count, 1)

        client.join()

    @mock.patch("posthog.client.get")
    def test_emergency_fallback_when_cache_empty_and_no_flags(self, mock_get):
        """When should_fetch=False but cache is empty and no flags loaded, fetch anyway."""
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = None  # Empty cache

        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        client._load_feature_flags()

        # Should call API due to emergency fallback
        mock_get.assert_called_once()

        # Should have called on_received
        self.assertEqual(self.cache_provider.on_received_call_count, 1)

        client.join()

    @mock.patch("posthog.client.get")
    def test_preserves_existing_flags_when_cache_returns_none(self, mock_get):
        """When cache returns None but client has flags, preserve existing flags."""
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = None  # Empty cache

        client = self._create_client_with_cache()

        # Pre-load flags (simulating a previous successful fetch)
        client.feature_flags = self.sample_flags_data["flags"]
        client.group_type_mapping = self.sample_flags_data["group_type_mapping"]
        client.cohorts = self.sample_flags_data["cohorts"]

        client._load_feature_flags()

        # Should NOT call API since we already have flags
        mock_get.assert_not_called()

        # Existing flags should be preserved
        self.assertEqual(len(client.feature_flags), 2)
        self.assertEqual(client.feature_flags[0]["key"], "test-flag")

        client.join()


class TestFetchCoordination(TestFlagDefinitionCacheProvider):
    """Tests for fetch coordination between workers."""

    @mock.patch("posthog.client.get")
    def test_calls_should_fetch_before_each_poll(self, mock_get):
        """should_fetch_flag_definitions is called before each poll cycle."""
        self.cache_provider.should_fetch_return_value = True

        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()

        # First poll
        client._load_feature_flags()
        self.assertEqual(self.cache_provider.should_fetch_call_count, 1)

        # Second poll
        client._load_feature_flags()
        self.assertEqual(self.cache_provider.should_fetch_call_count, 2)

        client.join()

    @mock.patch("posthog.client.get")
    def test_does_not_call_on_received_when_fetch_skipped(self, mock_get):
        """on_flag_definitions_received is NOT called when fetch is skipped."""
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = self.sample_flags_data

        client = self._create_client_with_cache()
        client._load_feature_flags()

        # Should not call on_received since we didn't fetch
        self.assertEqual(self.cache_provider.on_received_call_count, 0)

        client.join()

    @mock.patch("posthog.client.get")
    def test_stores_data_in_cache_after_api_fetch(self, mock_get):
        """on_flag_definitions_received receives the fetched data."""
        self.cache_provider.should_fetch_return_value = True

        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        client._load_feature_flags()

        # Should have stored data in cache
        self.assertEqual(self.cache_provider.on_received_call_count, 1)
        self.assertIsNotNone(self.cache_provider.stored_data)
        self.assertEqual(len(self.cache_provider.stored_data["flags"]), 2)

        client.join()

    @mock.patch("posthog.client.get")
    def test_304_not_modified_does_not_update_cache(self, mock_get):
        """When API returns 304 Not Modified, cache should not be updated."""
        self.cache_provider.should_fetch_return_value = True

        # First fetch to populate flags and ETag
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        client._load_feature_flags()

        # Verify initial fetch worked
        self.assertEqual(self.cache_provider.on_received_call_count, 1)
        self.assertEqual(len(client.feature_flags), 2)

        # Second fetch returns 304 Not Modified
        mock_get.return_value = GetResponse(
            data=None, etag="test-etag", not_modified=True
        )

        client._load_feature_flags()

        # API was called twice
        self.assertEqual(mock_get.call_count, 2)

        # should_fetch was called twice
        self.assertEqual(self.cache_provider.should_fetch_call_count, 2)

        # on_received should NOT be called again (304 = no new data)
        self.assertEqual(self.cache_provider.on_received_call_count, 1)

        # Flags should still be present
        self.assertEqual(len(client.feature_flags), 2)

        client.join()


class TestErrorHandling(TestFlagDefinitionCacheProvider):
    """Tests for error handling in cache provider operations."""

    @mock.patch("posthog.client.get")
    def test_should_fetch_error_defaults_to_fetching(self, mock_get):
        """When should_fetch throws an error, default to fetching from API."""
        self.cache_provider.should_fetch_error = Exception("Lock acquisition failed")

        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        client._load_feature_flags()

        # Should still fetch from API
        mock_get.assert_called_once()

        # Flags should be loaded
        self.assertEqual(len(client.feature_flags), 2)

        client.join()

    @mock.patch("posthog.client.get")
    def test_get_error_falls_back_to_api_fetch_when_no_flags_loaded(self, mock_get):
        """When get_flag_definitions throws and no flags are loaded, fetch from API."""
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.get_error = Exception("Cache read failed")

        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        client._load_feature_flags()

        # Should fall back to API
        mock_get.assert_called_once()

        client.join()

    @mock.patch("posthog.client.get")
    def test_get_error_keeps_loaded_flags_without_api_fetch(self, mock_get):
        """When get_flag_definitions throws and flags are loaded, keep them."""
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = self.sample_flags_data

        client = self._create_client_with_cache()
        client._load_feature_flags()
        self.cache_provider.get_error = Exception("Cache read failed")

        with self.assertLogs("posthog", level="ERROR") as logs:
            client._load_feature_flags()

        mock_get.assert_not_called()
        self.assertEqual(len(client.feature_flags), 2)
        self.assertIn("Cache provider get error", "\n".join(logs.output))

        client.join()

    @mock.patch("posthog.client.get")
    def test_on_received_error_keeps_flags_in_memory(self, mock_get):
        """When on_flag_definitions_received throws, flags are still in memory."""
        self.cache_provider.should_fetch_return_value = True
        self.cache_provider.on_received_error = Exception("Cache write failed")

        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        client._load_feature_flags()

        # Flags should still be loaded in memory despite cache error
        self.assertEqual(len(client.feature_flags), 2)
        self.assertEqual(client.feature_flags[0]["key"], "test-flag")

        client.join()

    @mock.patch("posthog.client.get")
    def test_shutdown_error_is_logged_but_continues(self, mock_get):
        """When shutdown throws an error, it's logged but shutdown continues."""
        self.cache_provider.shutdown_error = Exception("Lock release failed")

        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        client._load_feature_flags()

        # Should not raise when joining
        client.join()

        # Shutdown was called
        self.assertEqual(self.cache_provider.shutdown_call_count, 1)


class TestAsyncCacheProvider(TestFlagDefinitionCacheProvider):
    """Tests for async FlagDefinitionCacheProvider implementations."""

    def setUp(self):
        super().setUp()
        self.cache_provider = AsyncMockCacheProvider()

    @mock.patch("posthog.client.get")
    def test_awaits_async_provider_for_cached_data(self, mock_get):
        """Async providers can serve cached data without an API fetch."""
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = self.sample_flags_data

        client = self._create_client_with_cache()
        client._load_feature_flags()

        mock_get.assert_not_called()
        self.assertEqual(self.cache_provider.should_fetch_call_count, 1)
        self.assertEqual(self.cache_provider.get_call_count, 1)
        self.assertEqual(len(client.feature_flags), 2)
        self.assertEqual(client.feature_flags[0]["key"], "test-flag")
        self.assertEqual(len(set(self.cache_provider.loop_ids)), 1)

        client.join()

    @mock.patch("posthog.client.get")
    def test_awaits_async_provider_for_cached_data_with_gate_enabled(self, mock_get):
        """A cache provider serving a stored gate=True round-trips it onto the
        client, so an external cache hit doesn't silently disable minimization."""
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = {
            **self.sample_flags_data,
            "minimal_flag_called_events": True,
        }

        client = self._create_client_with_cache()
        client._load_feature_flags()

        mock_get.assert_not_called()
        self.assertIs(client._minimal_flag_called_events, True)

        client.join()

    @mock.patch("posthog.client.get")
    def test_awaits_async_provider_when_fetching_from_api(self, mock_get):
        """Async should_fetch and on_received methods are awaited."""
        self.cache_provider.should_fetch_return_value = True
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        client._load_feature_flags()

        mock_get.assert_called_once()
        self.assertEqual(self.cache_provider.should_fetch_call_count, 1)
        self.assertEqual(self.cache_provider.get_call_count, 0)
        self.assertEqual(self.cache_provider.on_received_call_count, 1)
        # The stored payload carries the minimal $feature_flag_called gate alongside
        # the flag definitions so it survives cache round-trips.
        self.assertEqual(
            self.cache_provider.stored_data,
            {
                **self.sample_flags_data,
                "minimal_flag_called_events": False,
                "property_matching_version": 1,
            },
        )
        self.assertEqual(len(set(self.cache_provider.loop_ids)), 1)

        client.join()

    @mock.patch("posthog.client.get")
    def test_reuses_async_provider_loop_across_polls_and_shutdown(self, mock_get):
        """All async cache provider methods run on one reusable event loop."""
        self.cache_provider.should_fetch_return_value = True
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        client._load_feature_flags()
        client._load_feature_flags()
        client.join()

        self.assertEqual(self.cache_provider.should_fetch_call_count, 2)
        self.assertEqual(self.cache_provider.on_received_call_count, 2)
        self.assertEqual(self.cache_provider.shutdown_call_count, 1)
        self.assertEqual(len(set(self.cache_provider.loop_ids)), 1)
        self.assertEqual(len(set(self.cache_provider.thread_ids)), 1)

    @mock.patch("posthog.client.get")
    def test_an_awaitable_with_no_time_left_does_not_block_later_calls(self, mock_get):
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = self.sample_flags_data
        client = self._create_client_with_cache()
        client._load_feature_flags()
        loop = client._flag_definition_cache_provider_async_runner._loop
        blocked = threading.Event()
        release = threading.Event()

        async def block_loop():
            blocked.set()
            release.wait(2)

        # Keeps the loop busy, so it can only pick the awaitable up after the
        # caller has given up on it.
        asyncio.run_coroutine_threadsafe(block_loop(), loop)
        self.assertTrue(blocked.wait(1))
        awaitable = self.cache_provider.get_flag_definitions()
        try:
            with self.assertRaises(TimeoutError):
                client._run_flag_definition_cache_provider_awaitable(
                    awaitable, time.monotonic()
                )
        finally:
            release.set()
        self.assertIsNone(awaitable.cr_frame)

        client.feature_flags = None
        client._load_feature_flags()
        self.assertEqual(len(client.feature_flags), 2)
        client.join()
        self.assertEqual(self.cache_provider.shutdown_call_count, 1)
        mock_get.assert_not_called()

    @mock.patch("posthog.client.get")
    def test_async_provider_can_load_while_caller_loop_is_running(self, mock_get):
        """Async providers work even when called from an async app context."""
        self.cache_provider.should_fetch_return_value = True
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()

        async def load_flags():
            client._load_feature_flags()

        asyncio.run(load_flags())

        self.assertEqual(len(client.feature_flags), 2)
        self.assertEqual(self.cache_provider.on_received_call_count, 1)

        client.join()

    @mock.patch("posthog.client.get")
    def test_async_should_fetch_error_defaults_to_fetching(self, mock_get):
        """Async should_fetch errors fail open to an API fetch."""
        self.cache_provider.should_fetch_error = Exception("Lock acquisition failed")
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        client._load_feature_flags()

        mock_get.assert_called_once()
        self.assertEqual(len(client.feature_flags), 2)

        client.join()

    @mock.patch("posthog.client.get")
    def test_async_get_error_keeps_loaded_flags_without_api_fetch(self, mock_get):
        """Async get_flag_definitions errors keep loaded flags without an API fetch."""
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = self.sample_flags_data

        client = self._create_client_with_cache()
        client._load_feature_flags()
        self.cache_provider.get_error = Exception("Cache read failed")
        client._load_feature_flags()

        mock_get.assert_not_called()
        self.assertEqual(len(client.feature_flags), 2)

        client.join()

    @mock.patch("posthog.client.get")
    def test_async_get_error_falls_back_to_api_fetch(self, mock_get):
        """Async get_flag_definitions errors fail open to an API fetch."""
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.get_error = Exception("Cache read failed")
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        client._load_feature_flags()

        mock_get.assert_called_once()
        self.assertEqual(len(client.feature_flags), 2)

        client.join()

    @mock.patch("posthog.client.get")
    def test_async_on_received_error_keeps_flags_in_memory(self, mock_get):
        """Async store errors do not discard freshly fetched flag definitions."""
        self.cache_provider.should_fetch_return_value = True
        self.cache_provider.on_received_error = Exception("Cache write failed")
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        client._load_feature_flags()

        self.assertEqual(len(client.feature_flags), 2)
        self.assertEqual(client.feature_flags[0]["key"], "test-flag")

        client.join()

    @mock.patch("posthog.client.get")
    def test_async_shutdown_error_is_logged_but_continues(self, mock_get):
        """Async shutdown errors are logged and do not escape join()."""
        self.cache_provider.shutdown_error = Exception("Async lock release failed")
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        client._load_feature_flags()
        client.join()

        self.assertEqual(self.cache_provider.shutdown_call_count, 1)


class HangingAsyncCacheProvider(MockCacheProvider):
    """An async provider whose selected methods never resolve."""

    def __init__(self, hanging_methods):
        super().__init__()
        self.hanging_methods = set(hanging_methods)
        self.cancelled_methods: list = []

    async def _maybe_hang(self, method):
        if method in self.hanging_methods:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled_methods.append(method)
                raise

    async def get_flag_definitions(self) -> Optional[FlagDefinitionCacheData]:
        await self._maybe_hang("get")
        return super().get_flag_definitions()

    async def should_fetch_flag_definitions(self) -> bool:
        await self._maybe_hang("should_fetch")
        return super().should_fetch_flag_definitions()

    async def on_flag_definitions_received(self, data: FlagDefinitionCacheData) -> None:
        await self._maybe_hang("store")
        super().on_flag_definitions_received(data)

    async def shutdown(self) -> None:
        await self._maybe_hang("shutdown")
        super().shutdown()


@mock.patch("posthog.client._FLAG_DEFINITION_CACHE_PROVIDER_TIMEOUT_SECONDS", 0.05)
class TestAsyncCacheProviderTimeout(TestFlagDefinitionCacheProvider):
    """Hung async provider calls time out and use the provider error fallbacks."""

    def _wait_for_cancelled(self, method):
        for _ in range(100):
            if method in self.cache_provider.cancelled_methods:
                return
            time.sleep(0.01)
        self.fail(f"{method} was not cancelled")

    @mock.patch("posthog.client.get")
    def test_should_fetch_timeout_fetches_from_api(self, mock_get):
        self.cache_provider = HangingAsyncCacheProvider({"should_fetch"})
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        with self.assertLogs("posthog", level="ERROR") as logs:
            client._load_feature_flags()

        mock_get.assert_called_once()
        self.assertEqual(len(client.feature_flags), 2)
        self.assertIn("Cache provider should_fetch error", "\n".join(logs.output))
        self._wait_for_cancelled("should_fetch")

        client.join()

    @mock.patch("posthog.client.get")
    def test_get_timeout_keeps_loaded_flags(self, mock_get):
        self.cache_provider = HangingAsyncCacheProvider(set())
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = self.sample_flags_data

        client = self._create_client_with_cache()
        # The first call also starts the event loop, which can take longer than
        # the short limit on a slow machine; only the hanging call needs it.
        with mock.patch(
            "posthog.client._FLAG_DEFINITION_CACHE_PROVIDER_TIMEOUT_SECONDS", 5
        ):
            client._load_feature_flags()
        self.assertEqual(len(client.feature_flags), 2)
        self.cache_provider.hanging_methods.add("get")
        with self.assertLogs("posthog", level="ERROR") as logs:
            client._load_feature_flags()

        mock_get.assert_not_called()
        self.assertEqual(len(client.feature_flags), 2)
        self.assertIn("Cache provider get error", "\n".join(logs.output))
        self._wait_for_cancelled("get")

        client.join()

    @mock.patch("posthog.client.get")
    def test_store_timeout_keeps_fetched_flags_in_memory(self, mock_get):
        self.cache_provider = HangingAsyncCacheProvider({"store"})
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        with self.assertLogs("posthog", level="ERROR") as logs:
            client._load_feature_flags()

        self.assertEqual(len(client.feature_flags), 2)
        self.assertIn("Cache provider store error", "\n".join(logs.output))
        self._wait_for_cancelled("store")

        client.join()

    @mock.patch("posthog.client.get")
    def test_shutdown_right_after_a_timeout_still_runs(self, mock_get):
        self.cache_provider = HangingAsyncCacheProvider({"get"})
        self.cache_provider.should_fetch_return_value = False
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )
        client = self._create_client_with_cache()
        with self.assertLogs("posthog", level="ERROR"):
            client._load_feature_flags()

        client.shutdown()

        self.assertEqual(self.cache_provider.shutdown_call_count, 1)

    def test_shutdown_timeout_does_not_block_shutdown(self):
        self.cache_provider = HangingAsyncCacheProvider({"shutdown"})
        client = self._create_client_with_cache()

        with self.assertLogs("posthog", level="ERROR") as logs:
            client.shutdown()

        self.assertIn("Cache provider shutdown error", "\n".join(logs.output))
        self.assertIsNone(client._flag_definition_cache_provider_async_runner)
        self._wait_for_cancelled("shutdown")


class BlockingCacheProvider(MockCacheProvider):
    """A sync provider whose selected methods block until released."""

    def __init__(self, blocking_methods):
        super().__init__()
        self.blocking_methods = set(blocking_methods)
        self.release = threading.Event()
        self.blocked = threading.Event()
        self.blocked_methods: list = []

    def _maybe_block(self, method):
        if method in self.blocking_methods:
            self.blocked_methods.append(method)
            self.blocked.set()
            self.release.wait()

    def get_flag_definitions(self) -> Optional[FlagDefinitionCacheData]:
        self._maybe_block("get")
        return super().get_flag_definitions()

    def should_fetch_flag_definitions(self) -> bool:
        self._maybe_block("should_fetch")
        return super().should_fetch_flag_definitions()

    def on_flag_definitions_received(self, data: FlagDefinitionCacheData) -> None:
        self._maybe_block("store")
        super().on_flag_definitions_received(data)

    def shutdown(self) -> None:
        self._maybe_block("shutdown")
        super().shutdown()


@mock.patch("posthog.client._FLAG_DEFINITION_CACHE_PROVIDER_TIMEOUT_SECONDS", 0.05)
class TestSyncCacheProviderTimeout(TestFlagDefinitionCacheProvider):
    """Blocking sync provider calls time out and use the provider error fallbacks."""

    def tearDown(self):
        release = getattr(self.cache_provider, "release", None)
        if release is not None:
            release.set()

    @mock.patch("posthog.client.get")
    def test_should_fetch_timeout_fetches_from_api(self, mock_get):
        self.cache_provider = BlockingCacheProvider({"should_fetch"})
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        with self.assertLogs("posthog", level="ERROR") as logs:
            client._load_feature_flags()

        mock_get.assert_called_once()
        self.assertEqual(len(client.feature_flags), 2)
        self.assertIn("Cache provider should_fetch error", "\n".join(logs.output))

    @mock.patch("posthog.client.get")
    def test_get_timeout_keeps_loaded_flags(self, mock_get):
        self.cache_provider = BlockingCacheProvider(set())
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = self.sample_flags_data

        client = self._create_client_with_cache()
        # The first call also starts the worker thread, which can take longer than
        # the short limit on a slow machine; only the blocking call needs it.
        with mock.patch(
            "posthog.client._FLAG_DEFINITION_CACHE_PROVIDER_TIMEOUT_SECONDS", 5
        ):
            client._load_feature_flags()
        self.assertEqual(len(client.feature_flags), 2)
        self.cache_provider.blocking_methods.add("get")
        with self.assertLogs("posthog", level="ERROR") as logs:
            client._load_feature_flags()

        mock_get.assert_not_called()
        self.assertEqual(len(client.feature_flags), 2)
        self.assertIn("Cache provider get error", "\n".join(logs.output))

    @mock.patch("posthog.client.get")
    def test_store_timeout_keeps_fetched_flags_in_memory(self, mock_get):
        self.cache_provider = BlockingCacheProvider({"store"})
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        with self.assertLogs("posthog", level="ERROR") as logs:
            client._load_feature_flags()

        self.assertEqual(len(client.feature_flags), 2)
        self.assertIn("Cache provider store error", "\n".join(logs.output))

    @mock.patch("posthog.client.get")
    def test_async_shutdown_waits_for_a_timed_out_sync_call(self, mock_get):
        events = []
        shut_down = threading.Event()

        class MixedProvider(BlockingCacheProvider):
            async def shutdown(self) -> None:
                events.append(("shutdown", self.release.is_set()))
                shut_down.set()

        self.cache_provider = MixedProvider({"get"})
        self.cache_provider.should_fetch_return_value = False
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )
        client = self._create_client_with_cache()
        with self.assertLogs("posthog", level="ERROR"):
            client._load_feature_flags()

        with self.assertLogs("posthog", level="WARNING") as logs:
            client._shutdown_flag_definition_cache_provider()

        self.assertEqual(events, [])
        self.assertIn("Cache provider shutdown deferred", "\n".join(logs.output))
        self.cache_provider.release.set()
        self.assertTrue(shut_down.wait(2))
        self.assertEqual(events, [("shutdown", True)])

    @mock.patch("posthog.client.get")
    def test_read_failure_keeps_an_empty_loaded_snapshot_without_calling_the_api(
        self, mock_get
    ):
        self.cache_provider = MockCacheProvider()
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = {
            "flags": [],
            "group_type_mapping": {},
            "cohorts": {},
        }
        client = self._create_client_with_cache()
        client._load_feature_flags()
        self.assertEqual(client.feature_flags, [])

        self.cache_provider.get_error = RuntimeError("redis down")
        with self.assertLogs("posthog", level="ERROR"):
            client._load_feature_flags()

        mock_get.assert_not_called()

    @unittest.skipUnless(
        hasattr(inspect, "markcoroutinefunction"), "needs Python 3.12+"
    )
    def test_a_marked_coroutine_function_that_blocks_is_time_limited(self):
        import asyncio

        release = threading.Event()

        class BlocksBeforeReturning(MockCacheProvider):
            def get_flag_definitions(self):
                release.wait(2)
                return asyncio.sleep(0, None)

        BlocksBeforeReturning.get_flag_definitions = inspect.markcoroutinefunction(
            BlocksBeforeReturning.get_flag_definitions
        )
        self.cache_provider = BlocksBeforeReturning()
        client = self._create_client_with_cache()

        started = time.monotonic()
        try:
            with self.assertRaises(TimeoutError):
                client._call_flag_definition_cache_provider("get_flag_definitions")
            self.assertLess(time.monotonic() - started, 1)
        finally:
            release.set()

    def test_a_provider_timeout_error_does_not_block_later_calls(self):
        class FailsOnce(MockCacheProvider):
            calls = 0

            def get_flag_definitions(self):
                FailsOnce.calls += 1
                if FailsOnce.calls == 1:
                    raise TimeoutError("redis timed out")
                return None

        self.cache_provider = FailsOnce()
        client = self._create_client_with_cache()

        with self.assertRaisesRegex(TimeoutError, "redis timed out"):
            client._call_flag_definition_cache_provider("get_flag_definitions")
        self.assertIsNone(
            client._call_flag_definition_cache_provider("get_flag_definitions")
        )

    def test_shutdown_cannot_get_between_a_sync_call_and_its_awaitable(self):
        events = []

        class ReturnsAwaitable(MockCacheProvider):
            def get_flag_definitions(self):
                async def finish():
                    events.append("awaited")

                return finish()

            def shutdown(self) -> None:
                events.append("shutdown")

        self.cache_provider = ReturnsAwaitable()
        client = self._create_client_with_cache()
        runner = client._flag_definition_cache_provider_sync_runner
        original_release = runner._release
        shutdown = threading.Thread(
            target=client._shutdown_flag_definition_cache_provider
        )

        def release_then_let_shutdown_in(call_id):
            original_release(call_id)
            if not shutdown.is_alive() and "shutdown" not in events:
                shutdown.start()
                time.sleep(0.05)

        runner._release = release_then_let_shutdown_in
        try:
            client._call_flag_definition_cache_provider("get_flag_definitions")
        except Exception:
            pass
        shutdown.join(2)

        self.assertEqual(events, ["awaited", "shutdown"])

    @mock.patch("posthog.client.get")
    def test_no_provider_call_after_shutdown(self, mock_get):
        self.cache_provider = MockCacheProvider()
        self.cache_provider.should_fetch_return_value = True
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )
        client = self._create_client_with_cache()
        client._load_feature_flags()
        client._shutdown_flag_definition_cache_provider()
        calls = (
            self.cache_provider.should_fetch_call_count,
            self.cache_provider.on_received_call_count,
        )

        api_calls = mock_get.call_count

        with self.assertNoLogs("posthog", level="ERROR"):
            client._load_feature_flags()

        self.assertEqual(
            (
                self.cache_provider.should_fetch_call_count,
                self.cache_provider.on_received_call_count,
            ),
            calls,
        )
        self.assertEqual(mock_get.call_count, api_calls)

    @mock.patch("posthog.client.get")
    def test_provider_calls_refused_by_a_shutdown_they_waited_behind_are_not_logged(
        self, mock_get
    ):
        self.cache_provider = MockCacheProvider()
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )
        client = self._create_client_with_cache()
        original_call = client._call_flag_definition_cache_provider

        def call_waiting_behind_shutdown(method, *args):
            # The call passed the closed checks, then waited for the provider slot
            # while shutdown closed the provider.
            client._flag_definition_cache_provider_closed = True
            return original_call(method, *args)

        cases = {
            "should_fetch": lambda: client._load_feature_flags(),
            "get": lambda: client._load_flag_definitions_from_cache_provider(),
            "store": lambda: client._fetch_feature_flags_from_api(),
        }
        for name, run in cases.items():
            with self.subTest(name):
                client._flag_definition_cache_provider_closed = False
                with (
                    mock.patch.object(
                        client,
                        "_call_flag_definition_cache_provider",
                        side_effect=call_waiting_behind_shutdown,
                    ),
                    self.assertNoLogs("posthog", level="ERROR"),
                ):
                    run()

    @mock.patch("posthog.client.get")
    def test_sync_shutdown_waits_for_a_timed_out_async_call(self, mock_get):
        import asyncio

        events = []
        release = threading.Event()
        shut_down = threading.Event()

        class MixedProvider(MockCacheProvider):
            async def get_flag_definitions(self):
                try:
                    await asyncio.Event().wait()
                finally:
                    # Cancellation cleanup that blocks the loop until released.
                    release.wait(2)
                    events.append("get finished")

            def shutdown(self) -> None:
                events.append("shutdown")
                shut_down.set()

        self.cache_provider = MixedProvider()
        self.cache_provider.should_fetch_return_value = False
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )
        client = self._create_client_with_cache()
        with self.assertLogs("posthog", level="ERROR"):
            client._load_feature_flags()

        try:
            with self.assertLogs("posthog", level="WARNING") as logs:
                client._shutdown_flag_definition_cache_provider()

            self.assertNotIn("shutdown", events)
            self.assertIn("Cache provider shutdown deferred", "\n".join(logs.output))
        finally:
            release.set()
        self.assertTrue(shut_down.wait(2))
        self.assertEqual(events, ["get finished", "shutdown"])

    def test_a_call_queued_behind_shutdown_does_not_run_after_it(self):
        started = threading.Event()
        release = threading.Event()
        calls = []

        class SlowProvider(MockCacheProvider):
            def should_fetch_flag_definitions(self) -> bool:
                started.set()
                release.wait(2)
                calls.append("should_fetch")
                return False

            def get_flag_definitions(self):
                calls.append("get")
                return None

            def shutdown(self) -> None:
                calls.append("shutdown")

        self.cache_provider = SlowProvider()
        client = self._create_client_with_cache()
        first = threading.Thread(
            target=client._call_flag_definition_cache_provider,
            args=("should_fetch_flag_definitions",),
        )
        first.start()
        self.assertTrue(started.wait(1))
        errors = []

        def queued_get():
            try:
                client._call_flag_definition_cache_provider("get_flag_definitions")
            except Exception as error:
                errors.append(error)

        queued = threading.Thread(target=queued_get)
        queued.start()
        client._flag_definition_cache_provider_closed = True
        release.set()
        first.join(2)
        queued.join(2)

        self.assertNotIn("get", calls)
        self.assertTrue(errors)

    def test_shutdown_stops_the_worker_thread(self):
        self.cache_provider = MockCacheProvider()
        client = self._create_client_with_cache()
        client._call_flag_definition_cache_provider("get_flag_definitions")
        worker = client._flag_definition_cache_provider_sync_runner._worker
        self.assertIsNotNone(worker)

        client._shutdown_flag_definition_cache_provider()
        worker.join(2)

        self.assertFalse(worker.is_alive())

    def test_concurrent_async_calls_share_the_time_limit(self):
        import asyncio

        class HangingAsync(MockCacheProvider):
            async def get_flag_definitions(self):
                await asyncio.Event().wait()

        self.cache_provider = HangingAsync()
        client = self._create_client_with_cache()
        durations = []

        def call():
            started = time.monotonic()
            try:
                client._call_flag_definition_cache_provider("get_flag_definitions")
            except Exception:
                pass
            durations.append(time.monotonic() - started)

        threads = [threading.Thread(target=call) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(2)

        self.assertEqual(len(durations), 3)
        self.assertLess(max(durations), 0.1)

    def test_sync_method_returning_an_awaitable_shares_one_time_limit(self):
        import asyncio

        class SlowThenAwaitable(MockCacheProvider):
            def get_flag_definitions(self):
                time.sleep(0.03)
                return asyncio.sleep(0.04, None)

        self.cache_provider = SlowThenAwaitable()
        client = self._create_client_with_cache()

        with self.assertRaises(TimeoutError):
            client._call_flag_definition_cache_provider("get_flag_definitions")

    @mock.patch("posthog.client.get")
    def test_calls_fail_at_once_while_a_timed_out_call_is_running(self, mock_get):
        self.cache_provider = BlockingCacheProvider({"get"})
        self.cache_provider.should_fetch_return_value = False
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )
        client = self._create_client_with_cache()
        with self.assertLogs("posthog", level="ERROR"):
            client._load_feature_flags()

        with self.assertLogs("posthog", level="ERROR") as logs:
            client._load_feature_flags()

        self.assertEqual(self.cache_provider.should_fetch_call_count, 1)
        self.assertEqual(self.cache_provider.blocked_methods, ["get"])
        self.assertIn("Cache provider should_fetch error", "\n".join(logs.output))

    def test_shutdown_timeout_does_not_block_shutdown(self):
        self.cache_provider = BlockingCacheProvider({"shutdown"})
        client = self._create_client_with_cache()

        started = time.monotonic()
        with self.assertLogs("posthog", level="ERROR") as logs:
            client.shutdown()

        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.cache_provider.blocked_methods, ["shutdown"])
        self.assertIn("Cache provider shutdown error", "\n".join(logs.output))

    def test_shutdown_is_deferred_until_a_timed_out_call_ends(self):
        shut_down = threading.Event()
        calls_after_shutdown = []

        class RecordsShutdown(BlockingCacheProvider):
            def get_flag_definitions(self):
                if shut_down.is_set():
                    calls_after_shutdown.append("get")
                return super().get_flag_definitions()

            def shutdown(self) -> None:
                super().shutdown()
                shut_down.set()

        self.cache_provider = RecordsShutdown({"get"})
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = self.sample_flags_data
        client = self._create_client_with_cache()
        client.feature_flags = self.sample_flags_data["flags"]
        with self.assertLogs("posthog", level="ERROR"):
            client._load_feature_flags()

        started = time.monotonic()
        with self.assertLogs("posthog", level="WARNING") as logs:
            client.shutdown()

        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.cache_provider.shutdown_call_count, 0)
        self.assertIn("Cache provider shutdown deferred", "\n".join(logs.output))

        self.cache_provider.release.set()
        self.assertTrue(shut_down.wait(2))
        worker = client._flag_definition_cache_provider_sync_runner._worker
        if worker is not None:
            worker.join(2)
        self.assertEqual(self.cache_provider.shutdown_call_count, 1)
        self.assertEqual(calls_after_shutdown, [])
        self.assertTrue(client._flag_definition_cache_provider_sync_runner._closed)

    def test_shutdown_still_queued_when_its_wait_ends_is_deferred(self):
        shut_down = threading.Event()

        class RecordsShutdown(MockCacheProvider):
            def shutdown(self) -> None:
                super().shutdown()
                shut_down.set()

        self.cache_provider = RecordsShutdown()
        client = self._create_client_with_cache()
        runner = client._flag_definition_cache_provider_sync_runner
        runner.run(lambda: None, timeout=1)
        hold = threading.Event()
        self.addCleanup(hold.set)
        # Work outside a provider call, such as a dropped call, keeps the worker
        # busy until shutdown's wait has ended.
        runner._work.put(lambda: hold.wait(2))

        with self.assertLogs("posthog", level="WARNING") as logs:
            client._shutdown_flag_definition_cache_provider(time.monotonic() + 0.05)
        self.assertIn("Cache provider shutdown deferred", "\n".join(logs.output))
        hold.set()

        self.assertTrue(shut_down.wait(2))
        self.assertEqual(self.cache_provider.shutdown_call_count, 1)

    @mock.patch("posthog.client._MIN_POLL_INTERVAL_SECONDS", 0)
    def test_shutdown_does_not_hang_on_a_poller_blocked_in_the_provider(self):
        self.cache_provider = BlockingCacheProvider(set())
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = self.sample_flags_data
        client = Client(
            FAKE_TEST_API_KEY,
            secret_key="test-personal-key",
            flag_definition_cache_provider=self.cache_provider,
            sync_mode=True,
            poll_interval=0.01,
        )
        client.load_feature_flags()
        self.cache_provider.blocking_methods.add("get")
        self.assertTrue(self.cache_provider.blocked.wait(2))
        self.assertEqual(self.cache_provider.blocked_methods, ["get"])

        started = time.monotonic()
        with self.assertLogs("posthog", level="WARNING") as logs:
            client.shutdown()
        self.assertIn("Cache provider shutdown deferred", "\n".join(logs.output))

        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(len(client.feature_flags), 2)
        # Let the abandoned poll finish here, so it can't reach a later test's mocks.
        self.cache_provider.release.set()
        client.poller.join(2)
        self.assertFalse(client.poller.is_alive())

    def test_concurrent_call_fails_at_once_while_shutdown_waits_for_an_async_call(
        self,
    ):
        cleanup_started = threading.Event()
        release = threading.Event()

        class StuckCleanupProvider(MockCacheProvider):
            async def get_flag_definitions(self):
                try:
                    await asyncio.Event().wait()
                finally:
                    cleanup_started.set()
                    release.wait(5)

        self.cache_provider = StuckCleanupProvider()
        shutdown_thread = None
        with mock.patch(
            "posthog.client._FLAG_DEFINITION_CACHE_PROVIDER_TIMEOUT_SECONDS", 0.5
        ):
            client = Client(
                FAKE_TEST_API_KEY,
                flag_definition_cache_provider=self.cache_provider,
                sync_mode=True,
                enable_local_evaluation=False,
            )
            try:
                with self.assertLogs("posthog", level="ERROR"):
                    client._load_feature_flags()
                self.assertTrue(cleanup_started.wait(1.0))
                shutdown_thread = threading.Thread(
                    target=client._shutdown_flag_definition_cache_provider
                )
                shutdown_thread.start()
                time.sleep(0.05)
                started = time.monotonic()
                with self.assertRaisesRegex(RuntimeError, "has been shut down"):
                    client._call_flag_definition_cache_provider("get_flag_definitions")
                self.assertLess(time.monotonic() - started, 0.15)
            finally:
                release.set()
                if shutdown_thread is not None:
                    shutdown_thread.join(2.0)

    def test_shutdown_queued_behind_an_async_call_waits_for_its_cancellation(self):
        call_started = threading.Event()
        events = []

        class SlowCleanupProvider(MockCacheProvider):
            async def get_flag_definitions(self):
                call_started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    # Cancellation cleanup that ends within shutdown's own limit.
                    time.sleep(0.2)
                    events.append("get finished")

            def shutdown(self) -> None:
                events.append("shutdown")

        self.cache_provider = SlowCleanupProvider()
        with mock.patch(
            "posthog.client._FLAG_DEFINITION_CACHE_PROVIDER_TIMEOUT_SECONDS", 1.0
        ):
            client = Client(
                FAKE_TEST_API_KEY,
                flag_definition_cache_provider=self.cache_provider,
                sync_mode=True,
                enable_local_evaluation=False,
            )
            load = threading.Thread(target=client._load_feature_flags)
            # The read times out after shutdown closed the provider, so it isn't
            # reported.
            with self.assertNoLogs("posthog", level="ERROR"):
                load.start()
                self.assertTrue(call_started.wait(1))
                # Queued behind the async call, which times out while it waits,
                # with time left for the call's cancellation cleanup.
                time.sleep(0.4)
                client._shutdown_flag_definition_cache_provider()
                load.join(2)

        self.assertEqual(events, ["get finished", "shutdown"])

    @mock.patch("posthog.client._MIN_POLL_INTERVAL_SECONDS", 0)
    def test_shutdown_during_a_blocked_should_fetch_does_not_fetch(self):
        self.cache_provider = BlockingCacheProvider(set())
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = self.sample_flags_data

        with (
            mock.patch(
                "posthog.client._FLAG_DEFINITION_CACHE_PROVIDER_TIMEOUT_SECONDS", 0.08
            ),
            mock.patch(
                "posthog.client.get",
                return_value=GetResponse(
                    data=self.sample_flags_data, etag="e1", not_modified=False
                ),
            ) as mock_get,
        ):
            client = Client(
                FAKE_TEST_API_KEY,
                secret_key="test-personal-key",
                flag_definition_cache_provider=self.cache_provider,
                sync_mode=True,
                poll_interval=0.01,
            )
            try:
                client.load_feature_flags()
                self.cache_provider.blocking_methods.add("should_fetch")
                self.assertTrue(self.cache_provider.blocked.wait(2))
                self.assertIn("should_fetch", self.cache_provider.blocked_methods)
                time.sleep(0.03)
                client.shutdown()
                self.cache_provider.release.set()
                if client.poller is not None:
                    client.poller.join(2.0)
                mock_get.assert_not_called()
            finally:
                self.cache_provider.release.set()

    @mock.patch("posthog.client.get")
    def test_shutdown_closes_the_provider_before_flushing_events(self, mock_get):
        self.cache_provider = MockCacheProvider()
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = self.sample_flags_data
        client = Client(
            FAKE_TEST_API_KEY,
            secret_key="test-personal-key",
            flag_definition_cache_provider=self.cache_provider,
            sync_mode=True,
            poll_interval=3600,
        )
        closed_during_flush = []
        original = client._flush_or_discard_queues

        def flush(errors):
            closed_during_flush.append(client._flag_definition_cache_provider_closed)
            return original(errors)

        client._flush_or_discard_queues = flush
        client.load_feature_flags()

        client.shutdown()

        self.assertEqual(closed_during_flush, [True])

    @mock.patch("posthog.client.get")
    def test_shutdown_closes_the_provider_before_flushing_without_a_poller(
        self, mock_get
    ):
        for name, options in (
            ("local evaluation off", {"enable_local_evaluation": False}),
            ("before the first load", {}),
        ):
            with self.subTest(name):
                self.cache_provider = MockCacheProvider()
                client = Client(
                    FAKE_TEST_API_KEY,
                    secret_key="test-personal-key",
                    flag_definition_cache_provider=self.cache_provider,
                    sync_mode=True,
                    **options,
                )
                self.assertIsNone(client.poller)
                closed_during_flush = []
                original = client._flush_or_discard_queues

                def flush(errors, client=client, original=original):
                    closed_during_flush.append(
                        client._flag_definition_cache_provider_closed
                    )
                    return original(errors)

                client._flush_or_discard_queues = flush

                client.shutdown()

                self.assertEqual(closed_during_flush, [True])

    @mock.patch("posthog.client.get")
    def test_a_load_finishing_after_shutdown_starts_no_poller(self, mock_get):
        for name, method in (("shutdown", "shutdown"), ("join", "join")):
            with self.subTest(name):
                self.cache_provider = MockCacheProvider()
                self.cache_provider.stored_data = self.sample_flags_data
                client = Client(
                    FAKE_TEST_API_KEY,
                    flag_definition_cache_provider=self.cache_provider,
                    sync_mode=True,
                    poll_interval=3600,
                )
                getattr(client, method)()

                client.load_feature_flags()

                self.assertIsNone(client.poller)

    @mock.patch("posthog.client.get")
    def test_a_fetch_finishing_after_shutdown_skips_the_store_quietly(self, mock_get):
        self.cache_provider = MockCacheProvider()
        client = self._create_client_with_cache()

        def respond(*args, **kwargs):
            # Shutdown closes the provider while the request is in flight.
            client._flag_definition_cache_provider_closed = True
            return GetResponse(
                data=self.sample_flags_data, etag="test-etag", not_modified=False
            )

        mock_get.side_effect = respond

        with self.assertNoLogs("posthog", level="ERROR"):
            client._fetch_feature_flags_from_api()

        self.assertEqual(len(client.feature_flags), 2)
        self.assertEqual(self.cache_provider.on_received_call_count, 0)

    @mock.patch("posthog.client.get")
    def test_a_store_waiting_for_the_write_lock_skips_once_shutdown_closes(
        self, mock_get
    ):
        self.cache_provider = MockCacheProvider()
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )
        client = self._create_client_with_cache()
        waiting_for_lock = threading.Event()
        write_lock = client._flag_definition_cache_write_lock

        class SignalingLock:
            def __enter__(self):
                waiting_for_lock.set()
                return write_lock.__enter__()

            def __exit__(self, *exc):
                return write_lock.__exit__(*exc)

        client._flag_definition_cache_write_lock = SignalingLock()
        fetch = threading.Thread(target=client._fetch_feature_flags_from_api)
        with self.assertNoLogs("posthog", level="ERROR"):
            with write_lock:
                fetch.start()
                self.assertTrue(waiting_for_lock.wait(2))
                client._flag_definition_cache_provider_closed = True
            fetch.join(2)

        self.assertFalse(fetch.is_alive())
        self.assertEqual(self.cache_provider.on_received_call_count, 0)

    def test_shutdown_waits_at_most_one_provider_limit_in_total(self):
        release = threading.Event()
        polling = threading.Event()
        get_started = threading.Event()

        class BlocksTheLoop(MockCacheProvider):
            async def get_flag_definitions(self):
                get_started.set()
                # Blocks the event loop thread, so even cancelling it can't end it.
                release.wait(5)

        self.cache_provider = BlocksTheLoop()
        limit = 0.4
        with mock.patch(
            "posthog.client._FLAG_DEFINITION_CACHE_PROVIDER_TIMEOUT_SECONDS", limit
        ):
            # Without a key, a load only reads the cache.
            client = Client(
                FAKE_TEST_API_KEY,
                flag_definition_cache_provider=self.cache_provider,
                sync_mode=True,
                enable_local_evaluation=False,
            )
            try:
                with self.assertLogs("posthog", level="ERROR"):
                    client._load_feature_flags()
                self.assertTrue(get_started.wait(1))

                def blocked_poll():
                    polling.set()
                    release.wait(5)

                client.poller = Poller(
                    interval=timedelta(seconds=0.01), execute=blocked_poll
                )
                client.poller.start()
                self.assertTrue(polling.wait(1))

                started = time.monotonic()
                with self.assertLogs("posthog", level="WARNING"):
                    client.shutdown()
                elapsed = time.monotonic() - started
            finally:
                release.set()

        # The poller join, the provider shutdown and closing the event loop
        # would otherwise each wait a full limit.
        self.assertGreaterEqual(elapsed, limit)
        self.assertLess(elapsed, limit * 1.75)

    @mock.patch("posthog.client.get")
    def test_a_slow_definitions_fetch_leaves_an_idle_provider_its_shutdown_limit(
        self, mock_get
    ):
        in_get = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def slow_get(*args, **kwargs):
            in_get.set()
            release.wait(5)
            return GetResponse(
                data=self.sample_flags_data, etag="test-etag", not_modified=False
            )

        mock_get.side_effect = slow_get
        self.cache_provider = MockCacheProvider()
        client = self._create_client_with_cache()
        client.poller = Poller(
            interval=timedelta(seconds=0.01), execute=client._load_feature_flags
        )
        client.poller.start()
        self.assertTrue(in_get.wait(2))

        with self.assertNoLogs("posthog", level="WARNING"):
            client.shutdown()

        self.assertEqual(self.cache_provider.shutdown_call_count, 1)
        release.set()
        client.poller.join(2)
        self.assertFalse(client.poller.is_alive())
        self.assertEqual(self.cache_provider.on_received_call_count, 0)

    def test_a_provider_call_ending_while_the_poller_stops_keeps_the_shared_limit(
        self,
    ):
        get_blocked = threading.Event()
        release_get = threading.Event()
        release_shutdown = threading.Event()
        self.addCleanup(release_get.set)
        self.addCleanup(release_shutdown.set)

        class BlocksGetThenShutdown(MockCacheProvider):
            def get_flag_definitions(self):
                if self.get_call_count:
                    get_blocked.set()
                    release_get.wait(5)
                return super().get_flag_definitions()

            def shutdown(self):
                release_shutdown.wait(5)
                super().shutdown()

        self.cache_provider = BlocksGetThenShutdown()
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = self.sample_flags_data
        limit = 1.0
        with mock.patch(
            "posthog.client._FLAG_DEFINITION_CACHE_PROVIDER_TIMEOUT_SECONDS", limit
        ):
            client = self._create_client_with_cache()
            client._load_feature_flags()
            client.poller = Poller(
                interval=timedelta(seconds=0.01), execute=client._load_feature_flags
            )
            client.poller.start()
            self.assertTrue(get_blocked.wait(2))
            original_stop_poller = client._stop_poller

            def stop_poller(deadline):
                # The provider call ends while shutdown waits for the poller.
                threading.Timer(0.6, release_get.set).start()
                original_stop_poller(deadline)

            client._stop_poller = stop_poller
            started = time.monotonic()
            with self.assertLogs("posthog", level="ERROR"):
                client.shutdown()
            elapsed = time.monotonic() - started

        # A fresh limit for the provider's shutdown would take 1.6 limits.
        self.assertLess(elapsed, limit * 1.4)
        release_shutdown.set()
        client.poller.join(2)
        self.assertFalse(client.poller.is_alive())

    def test_shutdown_stops_waiting_for_a_blocked_poll(self):
        release = threading.Event()
        polling = threading.Event()
        shut_down = threading.Event()
        self.cache_provider.shutdown_error = None
        original_shutdown = self.cache_provider.shutdown

        def shutdown():
            original_shutdown()
            shut_down.set()

        self.cache_provider.shutdown = shutdown
        client = self._create_client_with_cache()

        def blocked_poll():
            polling.set()
            release.wait()

        client.poller = Poller(interval=timedelta(seconds=0.01), execute=blocked_poll)
        client.poller.start()
        try:
            self.assertTrue(polling.wait(1))
            started = time.monotonic()
            client.shutdown()
            self.assertLess(time.monotonic() - started, 2)
            # No provider call was running, so the provider shuts down inline.
            self.assertTrue(shut_down.is_set())
            self.assertEqual(self.cache_provider.shutdown_call_count, 1)
        finally:
            release.set()


class TestMalformedCacheData(TestFlagDefinitionCacheProvider):
    """Malformed cache data is a miss and leaves the loaded definitions in place."""

    MALFORMED_CACHE_DATA = {
        "not a dict": ["flags"],
        "empty dict": {},
        "empty list": [],
        "empty string": "",
        "zero": 0,
        "false": False,
        "flags missing": {"group_type_mapping": {}, "cohorts": {}},
        "flags null": {"flags": None, "group_type_mapping": {}, "cohorts": {}},
        "flags a dict": {
            "flags": {"key": "x"},
            "group_type_mapping": {},
            "cohorts": {},
        },
        "flags a string": {"flags": "x", "group_type_mapping": {}, "cohorts": {}},
        "flag not a dict": {"flags": ["x"], "group_type_mapping": {}, "cohorts": {}},
        "flag without key": {
            "flags": [{"active": True}],
            "group_type_mapping": {},
            "cohorts": {},
        },
        "flag with empty key": {
            "flags": [{"key": ""}],
            "group_type_mapping": {},
            "cohorts": {},
        },
        "flag with non-string key": {
            "flags": [{"key": 1}],
            "group_type_mapping": {},
            "cohorts": {},
        },
        "flag with whitespace-only key": {
            "flags": [{"key": "   ", "filters": {}}],
            "group_type_mapping": {},
            "cohorts": {},
        },
        "flag without filters": {
            "flags": [{"key": "x", "active": True}],
            "group_type_mapping": {},
            "cohorts": {},
        },
        **{
            f"flag with filters {name}": {
                "flags": [{"key": "x", "filters": filters}],
                "group_type_mapping": {},
                "cohorts": {},
            }
            for name, filters in (
                ("a string", "bad"),
                ("a list", []),
                ("an int", 123),
                ("true", True),
            )
        },
        "flags_v2 flag with filters a string": {
            "flags": [{"key": "x", "filters": {}}],
            "group_type_mapping": {},
            "cohorts": {},
            "flags_v2": [{"key": "y", "filters": "bad"}],
        },
        "group_type_mapping a list": {
            "flags": [{"key": "x", "filters": {}}],
            "group_type_mapping": [],
            "cohorts": {},
        },
        "cohorts a list": {
            "flags": [{"key": "x", "filters": {}}],
            "group_type_mapping": {},
            "cohorts": [],
        },
        "group_type_mapping null": {
            "flags": [{"key": "x", "filters": {}}],
            "group_type_mapping": None,
            "cohorts": {},
        },
        "cohorts null": {
            "flags": [{"key": "x", "filters": {}}],
            "group_type_mapping": {},
            "cohorts": None,
        },
        "flags_v2 flag without key": {
            "flags": [{"key": "x", "filters": {}}],
            "group_type_mapping": {},
            "cohorts": {},
            "flags_v2": [{"filters": {"version": 2}}],
        },
        "flags_v2 flag without filters": {
            "flags": [{"key": "x", "filters": {}}],
            "group_type_mapping": {},
            "cohorts": {},
            "flags_v2": [{"key": "y"}],
        },
    }

    def _assert_flags_unchanged(self, client, flags, flags_by_key, mapping, cohorts):
        self.assertIs(client.feature_flags, flags)
        self.assertIs(client.feature_flags_by_key, flags_by_key)
        self.assertIs(client.group_type_mapping, mapping)
        self.assertIs(client.cohorts, cohorts)

    @mock.patch("posthog.client.get")
    def test_malformed_cache_data_keeps_loaded_flags(self, mock_get):
        for name, data in self.MALFORMED_CACHE_DATA.items():
            with self.subTest(name):
                self.cache_provider = MockCacheProvider()
                self.cache_provider.should_fetch_return_value = False
                self.cache_provider.stored_data = self.sample_flags_data
                client = self._create_client_with_cache()
                client._load_feature_flags()
                flags = client.feature_flags
                flags_by_key = client.feature_flags_by_key
                mapping = client.group_type_mapping
                cohorts = client.cohorts
                self.cache_provider.stored_data = data

                with self.assertLogs("posthog", level="ERROR") as logs:
                    client._load_feature_flags()

                self._assert_flags_unchanged(
                    client, flags, flags_by_key, mapping, cohorts
                )
                self.assertIn(
                    "Cache provider returned malformed flag definitions",
                    "\n".join(logs.output),
                )
                mock_get.assert_not_called()
                client.join()

    @mock.patch("posthog.client.get")
    def test_cached_flags_with_null_filters_load_like_the_api(self, mock_get):
        # The legacy definitions endpoint can serve a flag whose stored filters
        # are JSON null, which the API path evaluates as empty filters.
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = {
            "flags": [
                {"key": "legacy-flag", "active": True, "filters": None},
                {"key": "x", "active": True, "filters": {"groups": []}},
            ],
            "group_type_mapping": {},
            "cohorts": {},
            "flags_v2": [{"key": "legacy-v2", "active": True, "filters": None}],
        }

        client = self._create_client_with_cache()
        with self.assertNoLogs("posthog", level="ERROR"):
            client._load_feature_flags()

        self.assertEqual(
            sorted(flag["key"] for flag in client.feature_flags),
            ["legacy-flag", "legacy-v2", "x"],
        )
        self.assertFalse(
            client.get_feature_flag("legacy-flag", "user", only_evaluate_locally=True)
        )
        mock_get.assert_not_called()

    @mock.patch("posthog.client.get")
    def test_malformed_cache_data_falls_back_to_api_when_no_flags_loaded(
        self, mock_get
    ):
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = {
            "flags": None,
            "group_type_mapping": {},
            "cohorts": {},
        }
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        with self.assertLogs("posthog", level="ERROR"):
            client._load_feature_flags()

        mock_get.assert_called_once()
        self.assertEqual(len(client.feature_flags), 2)

        client.join()

    @mock.patch("posthog.client.get")
    def test_cache_miss_falls_back_to_api_when_only_a_placeholder_is_loaded(
        self, mock_get
    ):
        # A 401 or 402 clears definitions to [] without loading any.
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = None
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )
        client = self._create_client_with_cache()
        client._set_feature_flags([], {})

        client._load_feature_flags()

        mock_get.assert_called_once()
        self.assertEqual(len(client.feature_flags), 2)

    @mock.patch("posthog.client.get")
    def test_flags_load_without_group_type_mapping_and_cohorts(self, mock_get):
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = {
            "flags": [{"key": "x", "active": True, "filters": {}}]
        }

        client = self._create_client_with_cache()
        client._load_feature_flags()

        self.assertEqual([flag["key"] for flag in client.feature_flags], ["x"])
        # Unknown to config version 2 flags, and empty to version 1 flags.
        self.assertIsNone(client.group_type_mapping)
        snapshot = client._local_evaluation_snapshot()
        self.assertEqual(snapshot["group_type_mapping"], {})
        self.assertEqual(client.cohorts, {})
        mock_get.assert_not_called()

        client.join()


class TestCacheProviderWithoutSecretKey(TestFlagDefinitionCacheProvider):
    """A client with a cache provider and no secret_key reads only from the cache."""

    def setUp(self):
        super().setUp()
        self.local_flag_data: FlagDefinitionCacheData = {
            "flags": [
                {
                    "key": "beta-ui",
                    "active": True,
                    "filters": {
                        "groups": [{"properties": [], "rollout_percentage": 100}]
                    },
                }
            ],
            "group_type_mapping": {},
            "cohorts": {},
        }

    def _create_keyless_client(self, **kwargs) -> Client:
        options = dict(
            flag_definition_cache_provider=self.cache_provider,
            sync_mode=True,
            poll_interval=3600,
        )
        options.update(kwargs)
        return Client(FAKE_TEST_API_KEY, **options)

    @mock.patch("posthog.client.get")
    def test_refresh_reads_cache_without_should_fetch_store_or_api(self, mock_get):
        self.cache_provider.stored_data = self.sample_flags_data
        client = self._create_keyless_client()

        client._load_feature_flags()

        self.assertEqual(len(client.feature_flags), 2)
        self.assertEqual(self.cache_provider.get_call_count, 1)
        self.assertEqual(self.cache_provider.should_fetch_call_count, 0)
        self.assertEqual(self.cache_provider.on_received_call_count, 0)
        mock_get.assert_not_called()

        client.join()

    @mock.patch("posthog.client.get")
    def test_flags_v2_that_is_null_or_not_a_list_counts_as_omitted(self, mock_get):
        for name, flags_v2 in (("null", None), ("dict", {"key": "y"}), ("string", "x")):
            with self.subTest(name):
                self.cache_provider = MockCacheProvider()
                self.cache_provider.stored_data = {
                    "flags": [{"key": "legacy-banner", "active": True, "filters": {}}],
                    "group_type_mapping": {},
                    "cohorts": {},
                    "flags_v2": flags_v2,
                }
                client = self._create_keyless_client()

                with self.assertNoLogs("posthog", level="ERROR"):
                    client.load_feature_flags()

                self.assertEqual(
                    [flag["key"] for flag in client.feature_flags], ["legacy-banner"]
                )
                mock_get.assert_not_called()
                client.join()

    @mock.patch("posthog.client.get")
    def test_falsey_provider_stores_fetched_definitions(self, mock_get):
        class EmptyIsFalseyProvider(MockCacheProvider):
            def __len__(self):
                return 0

        self.cache_provider = EmptyIsFalseyProvider()
        self.cache_provider.should_fetch_return_value = True
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )
        client = self._create_client_with_cache()

        client._load_feature_flags()

        self.assertEqual(self.cache_provider.should_fetch_call_count, 1)
        self.assertEqual(self.cache_provider.on_received_call_count, 1)
        client.join()

    @mock.patch("posthog.client.get")
    def test_falsey_provider_still_reads_only_from_cache(self, mock_get):
        class EmptyIsFalseyProvider(MockCacheProvider):
            def __len__(self):
                return 0 if self.stored_data is None else 1

        self.cache_provider = EmptyIsFalseyProvider()
        client = self._create_keyless_client()

        with self.assertNoLogs("posthog", level="WARNING"):
            client.load_feature_flags()

        self.assertIsNotNone(client.poller)
        self.assertEqual(self.cache_provider.get_call_count, 1)
        mock_get.assert_not_called()

        client.join()

    @mock.patch("posthog.client.get")
    def test_load_feature_flags_reads_cache_and_starts_poller(self, mock_get):
        self.cache_provider.stored_data = self.sample_flags_data
        client = self._create_keyless_client()

        with self.assertNoLogs("posthog", level="WARNING"):
            client.load_feature_flags()

        self.assertEqual(len(client.feature_flags), 2)
        self.assertIsNotNone(client.poller)
        self.assertTrue(client.poller.is_alive())
        self.assertEqual(self.cache_provider.should_fetch_call_count, 0)
        mock_get.assert_not_called()

        client.join()

    @mock.patch("posthog.client.flags")
    @mock.patch("posthog.client.get")
    def test_cold_cache_reads_are_left_to_the_running_poller(
        self, mock_get, mock_flags
    ):
        client = self._create_keyless_client()
        client.load_feature_flags()
        self.assertIsNone(client.feature_flags)
        self.assertTrue(client.poller.is_alive())

        for _ in range(3):
            self.assertIsNone(
                client.get_feature_flag("beta-ui", "user-1", only_evaluate_locally=True)
            )
            self.assertEqual(
                client.get_all_flags("user-1", only_evaluate_locally=True), {}
            )

        self.assertEqual(self.cache_provider.get_call_count, 1)
        mock_get.assert_not_called()
        mock_flags.assert_not_called()

        client.join()

    @mock.patch("posthog.client.get")
    def test_cache_miss_keeps_loaded_flags_without_warning(self, mock_get):
        self.cache_provider.stored_data = self.sample_flags_data
        client = self._create_keyless_client()
        client.load_feature_flags()
        self.cache_provider.stored_data = None

        with self.assertNoLogs("posthog", level="WARNING"):
            client.load_feature_flags()

        self.assertEqual(len(client.feature_flags), 2)
        mock_get.assert_not_called()

        client.join()

    @mock.patch("posthog.client.get")
    def test_cache_read_error_keeps_loaded_flags(self, mock_get):
        self.cache_provider.stored_data = self.sample_flags_data
        client = self._create_keyless_client()
        client._load_feature_flags()
        self.cache_provider.get_error = Exception("Cache read failed")

        with self.assertLogs("posthog", level="ERROR") as logs:
            client._load_feature_flags()

        self.assertEqual(len(client.feature_flags), 2)
        self.assertIn("Cache provider get error", "\n".join(logs.output))
        self.assertNotIn("secret_key", "\n".join(logs.output))
        mock_get.assert_not_called()

        client.join()

    @mock.patch("posthog.client.get")
    def test_reads_load_the_cache_lazily_with_polling_disabled(self, mock_get):
        clock = [0.0]
        client = self._create_keyless_client(poll_interval=0)
        client._definition_load_clock = lambda: clock[0]

        # A cold cache: the first read tries, and the next one waits for the backoff.
        self.assertIsNone(client.get_feature_flag("x", "user"))
        self.assertIsNone(client.get_feature_flag("x", "user"))
        self.assertEqual(self.cache_provider.get_call_count, 1)
        self.assertIsNone(client.poller)

        # Once the backoff passes, a read picks up the populated cache.
        self.cache_provider.stored_data = {
            "flags": [
                {
                    "key": "x",
                    "active": True,
                    "filters": {"groups": [{"rollout_percentage": 100}]},
                }
            ],
            "group_type_mapping": {},
            "cohorts": {},
        }
        clock[0] += 60
        self.assertTrue(client.get_feature_flag("x", "user"))
        self.assertEqual(self.cache_provider.get_call_count, 2)
        self.assertEqual(self.cache_provider.should_fetch_call_count, 0)
        mock_get.assert_not_called()

        client.join()

    @mock.patch("posthog.client.get")
    def test_a_loaded_empty_cache_snapshot_is_not_retried_with_polling_disabled(
        self, mock_get
    ):
        self.cache_provider.stored_data = {
            "flags": [],
            "group_type_mapping": {},
            "cohorts": {},
        }
        client = self._create_keyless_client(poll_interval=0)
        client._definition_load_clock = lambda: 1_000_000.0

        client.get_feature_flag("x", "user")
        client.get_feature_flag("x", "user")

        self.assertEqual(self.cache_provider.get_call_count, 1)
        mock_get.assert_not_called()

        client.join()

    @mock.patch("posthog.client._MIN_POLL_INTERVAL_SECONDS", 0)
    @mock.patch("posthog.client.get")
    def test_poller_refreshes_from_cache(self, mock_get):
        self.cache_provider.stored_data = self.sample_flags_data
        client = self._create_keyless_client(poll_interval=0.01)
        client.load_feature_flags()

        for _ in range(200):
            if self.cache_provider.get_call_count >= 3:
                break
            time.sleep(0.01)

        self.assertGreaterEqual(self.cache_provider.get_call_count, 3)
        self.assertEqual(self.cache_provider.should_fetch_call_count, 0)
        mock_get.assert_not_called()

        client.join()

    @mock.patch("posthog.client._MIN_POLL_INTERVAL_SECONDS", 0)
    @mock.patch("posthog.client.get")
    def test_poller_after_fork_refreshes_from_cache(self, mock_get):
        # Other tests' pollers can hit the shared mock, so only count requests
        # made from this client's poller thread.
        requesting_threads = []
        mock_get.side_effect = lambda *args, **kwargs: requesting_threads.append(
            threading.current_thread()
        )
        self.cache_provider.stored_data = self.sample_flags_data
        client = self._create_keyless_client(poll_interval=0.01)

        loaded = threading.Event()
        original_update = client._update_flag_state

        def update_flag_state(*args, **kwargs):
            try:
                return original_update(*args, **kwargs)
            finally:
                loaded.set()

        client._update_flag_state = update_flag_state

        client._reinit_after_fork()

        self.assertTrue(loaded.wait(2))

        self.assertGreaterEqual(self.cache_provider.get_call_count, 1)
        self.assertEqual(len(client.feature_flags), 2)
        self.assertEqual(self.cache_provider.should_fetch_call_count, 0)
        self.assertNotIn(client.poller, requesting_threads)

        client.join()

    @mock.patch("posthog.client.flags")
    @mock.patch("posthog.client.get")
    def test_lazy_local_evaluation_reads_cache(self, mock_get, mock_flags):
        self.cache_provider.stored_data = self.local_flag_data

        evaluations = {
            "feature_enabled": (
                lambda client: client.feature_enabled(
                    "beta-ui", "user-1", only_evaluate_locally=True
                ),
                True,
            ),
            "get_feature_flag": (
                lambda client: client.get_feature_flag(
                    "beta-ui", "user-1", only_evaluate_locally=True
                ),
                True,
            ),
            "get_all_flags": (
                lambda client: client.get_all_flags(
                    "user-1", only_evaluate_locally=True
                ),
                {"beta-ui": True},
            ),
        }

        for name, (evaluate, expected) in evaluations.items():
            with self.subTest(name):
                client = self._create_keyless_client()
                self.assertIsNone(client.feature_flags)
                self.assertEqual(evaluate(client), expected)
                self.assertEqual(len(client.feature_flags), 1)
                client.join()

        mock_get.assert_not_called()
        mock_flags.assert_not_called()
        self.assertEqual(self.cache_provider.should_fetch_call_count, 0)

    @mock.patch("posthog.client.flags")
    @mock.patch("posthog.client.get")
    def test_local_evaluation_opt_out_wins(self, mock_get, mock_flags):
        self.cache_provider.stored_data = self.local_flag_data
        client = self._create_keyless_client(enable_local_evaluation=False)

        self.assertIsNone(
            client.get_feature_flag("beta-ui", "user-1", only_evaluate_locally=True)
        )
        self.assertEqual(client.get_all_flags("user-1", only_evaluate_locally=True), {})
        client._reinit_after_fork()

        self.assertIsNone(client.poller)
        self.assertEqual(self.cache_provider.get_call_count, 0)
        mock_get.assert_not_called()
        mock_flags.assert_not_called()

        client.join()

    @mock.patch("posthog.client.flags")
    @mock.patch("posthog.client.get")
    def test_disabled_client_wins(self, mock_get, mock_flags):
        self.cache_provider.stored_data = self.local_flag_data
        client = self._create_keyless_client(disabled=True)

        self.assertIsNone(
            client.get_feature_flag("beta-ui", "user-1", only_evaluate_locally=True)
        )
        client.load_feature_flags()

        self.assertEqual(client.feature_flags, [])
        self.assertEqual(self.cache_provider.get_call_count, 0)
        mock_get.assert_not_called()
        mock_flags.assert_not_called()

        client.join()

    @mock.patch("posthog.client.flags")
    @mock.patch("posthog.client.get")
    def test_client_without_key_or_provider_is_unchanged(self, mock_get, mock_flags):
        client = Client(FAKE_TEST_API_KEY, sync_mode=True)

        self.assertIsNone(
            client.get_feature_flag("beta-ui", "user-1", only_evaluate_locally=True)
        )
        self.assertIsNone(client.feature_flags)
        with self.assertLogs("posthog", level="WARNING") as logs:
            client.load_feature_flags()

        self.assertIn("secret_key", "\n".join(logs.output))
        self.assertEqual(client.feature_flags, [])
        self.assertIsNone(client.poller)
        mock_get.assert_not_called()
        mock_flags.assert_not_called()

        client.join()


class TestShutdownLifecycle(TestFlagDefinitionCacheProvider):
    """Tests for shutdown lifecycle."""

    @mock.patch("posthog.client.get")
    def test_shutdown_calls_cache_provider_shutdown(self, mock_get):
        """Client shutdown calls cache provider shutdown."""
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        client._load_feature_flags()

        # Shutdown
        client.join()

        self.assertEqual(self.cache_provider.shutdown_call_count, 1)

    @mock.patch("posthog.client.get")
    def test_shutdown_called_even_without_fetching(self, mock_get):
        """Shutdown is called even when cache was used instead of fetching."""
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = self.sample_flags_data

        client = self._create_client_with_cache()
        client._load_feature_flags()
        client.join()

        # Shutdown should still be called
        self.assertEqual(self.cache_provider.shutdown_call_count, 1)

    @mock.patch("posthog.client.get")
    def test_multiple_join_calls_only_shutdown_once(self, mock_get):
        """Calling join() multiple times should only call cache provider shutdown once."""
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        client._load_feature_flags()

        # Call join multiple times
        client.join()
        client.join()
        client.join()

        self.assertEqual(self.cache_provider.shutdown_call_count, 1)


class TestBackwardCompatibility(TestFlagDefinitionCacheProvider):
    """Tests for backward compatibility without cache provider."""

    @mock.patch("posthog.client.get")
    def test_works_without_cache_provider(self, mock_get):
        """Client works normally without a cache provider configured."""
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        # Create client without cache provider
        client = Client(
            FAKE_TEST_API_KEY,
            secret_key="test-personal-key",
            sync_mode=True,
            enable_local_evaluation=False,
        )
        client._load_feature_flags()

        # Should fetch from API
        mock_get.assert_called_once()

        # Flags should be loaded
        self.assertEqual(len(client.feature_flags), 2)

        client.join()


class TestDataIntegrity(TestFlagDefinitionCacheProvider):
    """Tests for data integrity between cache and client state."""

    @mock.patch("posthog.client.get")
    def test_cached_flags_available_for_evaluation(self, mock_get):
        """Flags loaded from cache are available for local evaluation."""
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = {
            "flags": [
                {
                    "key": "test-flag",
                    "active": True,
                    "filters": {
                        "groups": [
                            {
                                "properties": [],
                                "rollout_percentage": 100,
                            }
                        ]
                    },
                }
            ],
            "group_type_mapping": {},
            "cohorts": {},
        }

        client = self._create_client_with_cache()
        client._load_feature_flags()

        # Flag should be accessible
        self.assertEqual(len(client.feature_flags), 1)
        self.assertEqual(client.feature_flags_by_key["test-flag"]["key"], "test-flag")

        client.join()

    @mock.patch("posthog.client.get")
    def test_group_type_mapping_loaded_from_cache(self, mock_get):
        """Group type mapping is correctly loaded from cache."""
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = self.sample_flags_data

        client = self._create_client_with_cache()
        client._load_feature_flags()

        self.assertEqual(client.group_type_mapping["0"], "company")
        self.assertEqual(client.group_type_mapping["1"], "project")

        client.join()

    @mock.patch("posthog.client.get")
    def test_cohorts_loaded_from_cache(self, mock_get):
        """Cohorts are correctly loaded from cache."""
        self.cache_provider.should_fetch_return_value = False
        self.cache_provider.stored_data = self.sample_flags_data

        client = self._create_client_with_cache()
        client._load_feature_flags()

        self.assertIn("1", client.cohorts)

        client.join()

    @mock.patch("posthog.client.get")
    def test_cache_updated_when_api_returns_new_data(self, mock_get):
        """State transition: cache has old data -> API returns new -> cache updated."""
        # Start with old cached data
        old_flags_data: FlagDefinitionCacheData = {
            "flags": [{"key": "old-flag", "active": True, "filters": {}}],
            "group_type_mapping": {},
            "cohorts": {},
        }
        self.cache_provider.stored_data = old_flags_data
        self.cache_provider.should_fetch_return_value = False

        client = self._create_client_with_cache()

        # First load from cache
        client._load_feature_flags()
        self.assertEqual(client.feature_flags[0]["key"], "old-flag")
        self.assertEqual(self.cache_provider.on_received_call_count, 0)

        # Now trigger API fetch with new data
        self.cache_provider.should_fetch_return_value = True
        new_flags_data: FlagDefinitionCacheData = {
            "flags": [{"key": "new-flag", "active": True, "filters": {}}],
            "group_type_mapping": {"0": "company"},
            "cohorts": {"1": {"properties": []}},
        }
        mock_get.return_value = GetResponse(
            data=new_flags_data, etag="new-etag", not_modified=False
        )

        client._load_feature_flags()

        # Verify new flags loaded
        self.assertEqual(client.feature_flags[0]["key"], "new-flag")
        self.assertEqual(client.group_type_mapping["0"], "company")

        # Verify cache was updated
        self.assertEqual(self.cache_provider.on_received_call_count, 1)
        self.assertEqual(self.cache_provider.stored_data["flags"][0]["key"], "new-flag")

        client.join()


class TestConcurrency(TestFlagDefinitionCacheProvider):
    """Tests for thread safety and concurrent access."""

    @mock.patch("posthog.client.get")
    def test_concurrent_load_feature_flags_is_thread_safe(self, mock_get):
        """Multiple threads calling _load_feature_flags should not cause errors."""
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        errors = []

        def load_flags():
            try:
                client._load_feature_flags()
            except Exception as e:
                errors.append(e)

        # Launch 5 threads concurrently
        threads = [threading.Thread(target=load_flags) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # Should complete without errors
        self.assertEqual(len(errors), 0, f"Unexpected errors: {errors}")

        # Flags should be loaded
        self.assertIsNotNone(client.feature_flags)
        self.assertEqual(len(client.feature_flags), 2)

        client.join()

    @mock.patch("posthog.client.get")
    def test_concurrent_async_load_feature_flags_uses_single_runner(self, mock_get):
        """Concurrent async provider calls share one runner loop and shut down cleanly."""
        self.cache_provider = AsyncMockCacheProvider()
        mock_get.return_value = GetResponse(
            data=self.sample_flags_data, etag="test-etag", not_modified=False
        )

        client = self._create_client_with_cache()
        errors = []
        barrier = threading.Barrier(10)

        def load_flags():
            try:
                barrier.wait()
                client._load_feature_flags()
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=load_flags) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(errors), 0, f"Unexpected errors: {errors}")
        self.assertEqual(len(client.feature_flags), 2)
        self.assertEqual(len(set(self.cache_provider.loop_ids)), 1)
        self.assertEqual(len(set(self.cache_provider.thread_ids)), 1)

        client.join()


class TestProtocolCompliance(unittest.TestCase):
    """Tests for Protocol compliance."""

    def test_mock_provider_is_protocol_instance(self):
        """MockCacheProvider satisfies FlagDefinitionCacheProvider protocol."""
        provider = MockCacheProvider()
        self.assertIsInstance(provider, FlagDefinitionCacheProvider)

    def test_async_mock_provider_is_protocol_instance(self):
        """AsyncMockCacheProvider satisfies FlagDefinitionCacheProvider protocol."""
        provider = AsyncMockCacheProvider()
        self.assertIsInstance(provider, FlagDefinitionCacheProvider)

    def test_incomplete_provider_is_not_protocol_instance(self):
        """Class missing methods is not a FlagDefinitionCacheProvider."""

        class IncompleteProvider:
            def get_flag_definitions(self):
                return None

        provider = IncompleteProvider()
        self.assertNotIsInstance(provider, FlagDefinitionCacheProvider)


if __name__ == "__main__":
    unittest.main()
