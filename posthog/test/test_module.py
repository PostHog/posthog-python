import datetime
import os
import unittest
from typing import get_type_hints
from unittest import mock

from parameterized import parameterized

import posthog
from posthog import CaptureCompression, Posthog
from posthog.capture_compression import CAPTURE_COMPRESSION_ENV_VAR
from posthog.consumer import MAX_MSG_SIZE
from posthog.test.capture_helpers import patch_capture_send, sent_batch


class TestModule(unittest.TestCase):
    posthog = None

    def _assert_enqueue_result(self, result):
        self.assertIsInstance(result, str)
        self.assertTrue(result)

    def setUp(self):
        patcher = patch_capture_send("consumer")
        self.transport = patcher.start()
        self.addCleanup(patcher.stop)
        self.on_error = mock.Mock()
        self.posthog = Posthog("testsecret", on_error=self.on_error)
        self.addCleanup(self.posthog.shutdown)

    def tearDown(self):
        self.on_error.assert_not_called()

    def test_track(self):
        res = self.posthog.capture("python module event", distinct_id="distinct_id")
        self._assert_enqueue_result(res)
        self.posthog.flush()
        self.transport.assert_called_once()
        event = sent_batch(self.transport)[0]
        self.assertEqual(event["event"], "python module event")
        self.assertEqual(event["distinct_id"], "distinct_id")
        self.assertEqual(event["uuid"], res)

    def test_alias(self):
        res = self.posthog.alias("previousId", "distinct_id")
        self._assert_enqueue_result(res)
        self.posthog.flush()
        self.transport.assert_called_once()
        event = sent_batch(self.transport)[0]
        self.assertEqual(event["event"], "$create_alias")
        self.assertEqual(event["distinct_id"], "previousId")
        self.assertEqual(event["properties"]["alias"], "distinct_id")
        self.assertEqual(event["uuid"], res)

    def test_flush(self):
        self.posthog.flush()

    def test_module_flush_forwards_timeout(self):
        with mock.patch.object(posthog, "_proxy") as proxy:
            posthog.flush(timeout_seconds=1.5)

        proxy.assert_called_once_with("flush", timeout_seconds=1.5)

    def test_module_capture_exception_forwards_level(self):
        error = ValueError("boom")
        with mock.patch.object(posthog, "_proxy") as proxy:
            posthog.capture_exception(error, level="warning")

        proxy.assert_called_once_with(
            "capture_exception", exception=error, level="warning"
        )


CAPTURE_SETTINGS = (
    "max_queue_size",
    "max_retries",
    "timeout",
    "capture_ai_max_queue_size",
    "capture_ai_timeout",
    "capture_ai_max_event_bytes",
    "compression",
)


def lane_settings(client):
    return {
        lane.name: (
            lane.queue.maxsize,
            lane.timeout,
            lane.max_retries,
            lane.size_limit.limit(),
        )
        for lane in (client._analytics_lane, client._ai_lane)
    }


class TestModuleLevelSetup(unittest.TestCase):
    def setUp(self):
        for setting in CAPTURE_SETTINGS:
            self.addCleanup(setattr, posthog, setting, getattr(posthog, setting))
            setattr(posthog, setting, None)
        self._original_default_client = posthog.default_client
        self._original_api_key = posthog.api_key
        self._original_project_api_key = posthog.project_api_key
        self._original_project_root = posthog.project_root
        self._original_super_options = posthog.super_options
        self._original_privacy_mode = posthog.privacy_mode
        self._original_disabled = posthog.disabled
        self._original_send = posthog.send
        posthog.default_client = None
        posthog.api_key = None
        posthog.project_api_key = None
        posthog.project_root = None
        posthog.privacy_mode = False
        posthog.disabled = False
        posthog.send = False

    def tearDown(self):
        posthog.default_client = self._original_default_client
        posthog.api_key = self._original_api_key
        posthog.project_api_key = self._original_project_api_key
        posthog.project_root = self._original_project_root
        posthog.super_options = self._original_super_options
        posthog.privacy_mode = self._original_privacy_mode
        posthog.disabled = self._original_disabled
        posthog.send = self._original_send

    @parameterized.expand(
        [
            ("unset", None),
            ("empty", ""),
            ("whitespace", " \n\t "),
        ]
    )
    def test_setup_configures_disabled_client_when_api_key_is_blank(
        self, _name, api_key
    ):
        posthog.api_key = api_key

        client = posthog.setup()

        self.assertIs(client, posthog.default_client)
        self.assertEqual(client.api_key, "")
        self.assertTrue(client.disabled)
        self.assertIsNone(posthog.capture("Module Python Event", distinct_id="john"))

    @parameterized.expand(
        [
            ("api_key", "api_key"),
            ("project_api_key", "project_api_key"),
        ]
    )
    def test_setup_keeps_client_disabled_for_personal_api_key(self, _name, setting):
        setattr(posthog, setting, " phx_not_a_real_key ")

        client = posthog.setup()

        # Module calls re-run setup(), which must not re-enable the client.
        self.assertIsNone(posthog.capture("Module Python Event", distinct_id="john"))
        self.assertIsNone(posthog.capture("Module Python Event", distinct_id="john"))
        self.assertIs(client, posthog.default_client)
        self.assertTrue(client.disabled)

    def test_setup_uses_project_api_key_when_api_key_is_unset(self):
        posthog.project_api_key = " phc_project_key "

        client = posthog.setup()

        self.assertEqual(client.api_key, "phc_project_key")
        self.assertFalse(client.disabled)

    def test_setup_prefers_project_api_key_over_api_key(self):
        posthog.api_key = "phc_api_key"
        posthog.project_api_key = "phc_project_key"

        client = posthog.setup()

        self.assertEqual(client.api_key, "phc_project_key")

    def test_setup_uses_api_key_when_project_api_key_is_blank(self):
        posthog.api_key = " phc_api_key "
        posthog.project_api_key = " \n\t "

        client = posthog.setup()

        self.assertEqual(client.api_key, "phc_api_key")
        self.assertFalse(client.disabled)

    @parameterized.expand(
        [
            ("project_root", "/path/to/project"),
            ("super_options", {"cookieless_mode": True}),
        ]
    )
    def test_setup_propagates_config(self, setting, value):
        posthog.api_key = "phc_test"
        setattr(posthog, setting, value)

        client = posthog.setup()

        self.assertEqual(getattr(client, setting), value)

    def test_setup_sizes_each_capture_lane_from_the_module_settings(self):
        posthog.api_key = "phc_test"
        posthog.max_queue_size = 7
        posthog.max_retries = 0
        posthog.timeout = 4
        posthog.capture_ai_max_queue_size = 3
        posthog.capture_ai_timeout = 9
        posthog.capture_ai_max_event_bytes = 2_000_000

        client = posthog.setup()

        analytics, ai = lane_settings(client).values()
        self.assertEqual(analytics, (7, 4, 0, MAX_MSG_SIZE))
        self.assertEqual(ai, (3, 9, 0, 2_000_000))

    def test_setup_keeps_the_client_defaults_for_unset_capture_settings(self):
        posthog.api_key = "phc_test"
        explicit = Posthog("phc_test", send=False)
        self.addCleanup(explicit.shutdown)

        self.assertEqual(lane_settings(posthog.setup()), lane_settings(explicit))

    @parameterized.expand(
        [
            ("enum", CaptureCompression.GZIP, None, CaptureCompression.GZIP),
            ("string", "deflate", None, CaptureCompression.DEFLATE),
            ("over_env", "gzip", "deflate", CaptureCompression.GZIP),
            ("env_fallback", None, "gzip", CaptureCompression.GZIP),
            ("default", None, None, CaptureCompression.NONE),
        ]
    )
    def test_setup_resolves_capture_compression_from_the_module_compression_setting(
        self, _name, module_value, env_value, expected
    ):
        posthog.api_key = "phc_test"
        posthog.compression = module_value
        env = {} if env_value is None else {CAPTURE_COMPRESSION_ENV_VAR: env_value}

        with mock.patch.dict(os.environ, env, clear=False):
            if env_value is None:
                os.environ.pop(CAPTURE_COMPRESSION_ENV_VAR, None)
            client = posthog.setup()

        self.assertEqual(client.capture_compression, expected)
        self.assertEqual(client.capture_ai_compression, CaptureCompression.NONE)

    def test_compression_setting_keeps_the_capture_compression_module_importable(
        self,
    ):
        posthog.compression = CaptureCompression.GZIP

        import posthog.capture_compression as capture_compression_module

        self.assertEqual(
            capture_compression_module.CAPTURE_COMPRESSION_ENV_VAR,
            CAPTURE_COMPRESSION_ENV_VAR,
        )

    def test_setup_propagates_and_updates_privacy_mode(self):
        posthog.api_key = "phc_test"
        posthog.privacy_mode = True

        client = posthog.setup()

        self.assertTrue(client.privacy_mode)

        posthog.privacy_mode = False

        self.assertIs(posthog.setup(), client)
        self.assertFalse(client.privacy_mode)


class TestModuleLevelWrappers(unittest.TestCase):
    """Test that module-level wrapper functions in posthog/__init__.py
    correctly propagate all parameters to the Client methods."""

    def setUp(self):
        self.mock_client = mock.MagicMock()
        self._original_client = posthog.default_client
        posthog.default_client = self.mock_client

    def tearDown(self):
        posthog.default_client = self._original_client

    def test_group_identify_propagates_distinct_id(self):
        posthog.group_identify(
            "company",
            "company_123",
            {"name": "Awesome Inc."},
            distinct_id="user_456",
            options={"cookieless_mode": True},
        )
        self.mock_client.group_identify.assert_called_once_with(
            group_type="company",
            group_key="company_123",
            properties={"name": "Awesome Inc."},
            timestamp=None,
            uuid=None,
            disable_geoip=None,
            distinct_id="user_456",
            options={"cookieless_mode": True},
        )

    def test_group_identify_distinct_id_defaults_to_none(self):
        posthog.group_identify("company", "company_123")
        call_kwargs = self.mock_client.group_identify.call_args[1]
        self.assertIsNone(call_kwargs["distinct_id"])

    @parameterized.expand([("group_identify",), ("alias",)])
    def test_timestamp_annotation_accepts_datetime_and_string(self, function_name):
        timestamp_type = get_type_hints(getattr(posthog, function_name))["timestamp"]
        self.assertEqual(timestamp_type, datetime.datetime | str | None)

    @parameterized.expand(
        [
            ("get_all_flags", "get_all_flags"),
            ("get_all_flags_and_payloads", "get_all_flags_and_payloads"),
        ]
    )
    def test_flag_keys_to_evaluate_propagated(self, _name, method_name):
        fn = getattr(posthog, method_name)
        fn("user_123", flag_keys_to_evaluate=["flag-1", "flag-2"])
        call_kwargs = getattr(self.mock_client, method_name).call_args[1]
        self.assertEqual(call_kwargs["flag_keys_to_evaluate"], ["flag-1", "flag-2"])

    @parameterized.expand(
        [
            ("get_all_flags", "get_all_flags"),
            ("get_all_flags_and_payloads", "get_all_flags_and_payloads"),
        ]
    )
    def test_flag_keys_to_evaluate_defaults_to_none(self, _name, method_name):
        fn = getattr(posthog, method_name)
        fn("user_123")
        call_kwargs = getattr(self.mock_client, method_name).call_args[1]
        self.assertIsNone(call_kwargs["flag_keys_to_evaluate"])
