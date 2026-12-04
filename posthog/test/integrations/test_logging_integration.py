import logging
import logging.handlers
import os
import queue
import threading
import unittest
from unittest import mock

from parameterized import parameterized

import posthog
from posthog.client import Client
from posthog.integrations.logging import PosthogLoggingHandler
from posthog.test.test_utils import FAKE_TEST_API_KEY


def _log_payment_failure(logger, order_id):
    logger.error("Payment failed for order %s", order_id)


def _log_through_helper(logger):
    # stacklevel=2 attributes the record to whoever called this helper.
    logger.error("logged through a helper", stacklevel=2)


class TestPosthogLoggingHandler(unittest.TestCase):
    def setUp(self):
        self.client = Client(FAKE_TEST_API_KEY, sync_mode=True)
        self.events = []
        self.client.capture = self._fake_capture

        self.logger = logging.getLogger(f"test_logging_integration.{self.id()}")
        self.logger.propagate = False
        self.logger.setLevel(logging.DEBUG)
        self.handler = PosthogLoggingHandler(client=self.client)
        self.logger.addHandler(self.handler)

    def tearDown(self):
        self.logger.handlers.clear()

    def _fake_capture(self, event, **kwargs):
        self.events.append((event, kwargs["properties"]))
        return f"uuid-{len(self.events)}"

    def _only_properties(self):
        self.assertEqual(len(self.events), 1)
        event, properties = self.events[0]
        self.assertEqual(event, "$exception")
        return properties

    def test_error_without_exception_is_captured_at_the_logging_call(self):
        _log_payment_failure(self.logger, 42)

        properties = self._only_properties()
        exception = properties["$exception_list"][0]
        self.assertEqual(
            exception["type"],
            f"Logger error ({__name__}._log_payment_failure)",
        )
        self.assertEqual(exception["value"], "Payment failed for order 42")
        self.assertIsNone(exception["module"])
        self.assertEqual(
            exception["mechanism"],
            {"type": "logger", "handled": True, "synthetic": True, "exception_id": 0},
        )
        frames = exception["stacktrace"]["frames"]
        self.assertEqual(frames[-1]["function"], "_log_payment_failure")
        self.assertEqual(frames[-2]["function"], self._testMethodName)
        stdlib_logging = os.path.dirname(logging.__file__)
        self.assertFalse(
            any(f["abs_path"].startswith(stdlib_logging) for f in frames), frames
        )
        self.assertEqual(properties["$exception_level"], "error")
        self.assertEqual(properties["$exception_source"], "python.logging")
        self.assertEqual(properties["logger_name"], self.logger.name)
        self.assertEqual(properties["log_message"], "Payment failed for order 42")

    def test_logged_exception_keeps_its_own_traceback(self):
        try:
            {}["missing"]
        except KeyError:
            self.logger.exception("Lookup failed")

        properties = self._only_properties()
        exception = properties["$exception_list"][0]
        self.assertEqual(exception["type"], "KeyError")
        self.assertEqual(exception["mechanism"]["synthetic"], False)
        self.assertEqual(exception["mechanism"]["handled"], True)
        self.assertEqual(
            exception["stacktrace"]["frames"][-1]["function"], self._testMethodName
        )
        self.assertEqual(properties["log_message"], "Lookup failed")

    def test_unraised_exception_gets_a_stack_ending_at_the_logging_call(self):
        self.logger.error("Rejected", exc_info=ValueError("bad input"))

        exception = self._only_properties()["$exception_list"][0]
        self.assertEqual(exception["type"], "ValueError")
        self.assertEqual(exception["mechanism"]["synthetic"], True)
        self.assertEqual(
            exception["stacktrace"]["frames"][-1]["function"], self._testMethodName
        )

    def test_stacklevel_moves_the_stack_to_the_attributed_caller(self):
        _log_through_helper(self.logger)

        exception = self._only_properties()["$exception_list"][0]
        self.assertEqual(
            exception["type"], f"Logger error ({__name__}.{self._testMethodName})"
        )
        self.assertEqual(
            exception["stacktrace"]["frames"][-1]["function"], self._testMethodName
        )

    def test_records_below_the_handler_level_are_not_captured(self):
        self.logger.warning("disk almost full")
        self.logger.info("started")

        self.assertEqual(self.events, [])

    @parameterized.expand(
        [
            ("critical", logging.CRITICAL, "fatal"),
            ("error", logging.ERROR, "error"),
            ("custom_between_warning_and_error", 35, "warning"),
            ("warning", logging.WARNING, "warning"),
        ]
    )
    def test_level_maps_to_exception_level(self, _name, levelno, expected):
        self.handler.setLevel(logging.WARNING)

        self.logger.log(levelno, "something happened")

        self.assertEqual(self._only_properties()["$exception_level"], expected)

    def test_exception_already_captured_is_not_sent_again(self):
        try:
            raise RuntimeError("boom")
        except RuntimeError as error:
            self.client.capture_exception(error)
            self.logger.exception("boom while charging")

        self.assertEqual(len(self.events), 1)

    def test_sdk_logging_during_capture_does_not_loop(self):
        # With log_captured_exceptions the SDK logs every capture at ERROR, which
        # reaches this handler when it sits on the root logger.
        self.client.log_captured_exceptions = True
        root = logging.getLogger()
        root.addHandler(self.handler)
        self.addCleanup(root.removeHandler, self.handler)
        self.logger.propagate = True

        self.logger.error("first")

        self.assertEqual(len(self.events), 1)

    def test_record_reaching_the_handler_twice_is_captured_once(self):
        parent = logging.getLogger(self.logger.name.rsplit(".", 1)[0])
        parent.addHandler(self.handler)
        self.addCleanup(parent.removeHandler, self.handler)
        self.logger.propagate = True

        self.logger.error("seen by two loggers")

        self.assertEqual(len(self.events), 1)

    def test_record_from_a_queue_listener_is_captured_without_a_stack(self):
        self.logger.handlers.clear()
        records = queue.Queue()
        self.logger.addHandler(logging.handlers.QueueHandler(records))
        listener = logging.handlers.QueueListener(records, self.handler)
        listener.start()
        try:
            self.logger.error("from the queue")
        finally:
            listener.stop()

        exception = self._only_properties()["$exception_list"][0]
        self.assertEqual(exception["value"], "from the queue")
        self.assertNotIn("stacktrace", exception)
        self.assertEqual(exception["mechanism"]["synthetic"], True)

    def test_rate_limiting_follows_the_client_options(self):
        self.client.enable_exception_autocapture_rate_limiting = True
        self.client.exception_autocapture_bucket_size = 3
        self.client.exception_autocapture_refill_interval_seconds = 3600

        for order_id in range(5):
            _log_payment_failure(self.logger, order_id)

        # The call that empties the bucket is itself limited.
        self.assertEqual(len(self.events), 2)

    def test_concurrent_records_are_all_captured(self):
        threads = [
            threading.Thread(target=_log_payment_failure, args=(self.logger, i))
            for i in range(10)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(len(self.events), 10)


class TestPosthogLoggingHandlerGlobalClient(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.multiple(
            posthog, default_client=None, api_key=None, project_api_key=None
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        self.logger = logging.getLogger(f"test_logging_integration.{self.id()}")
        self.logger.propagate = False
        self.logger.addHandler(PosthogLoggingHandler())
        self.addCleanup(self.logger.handlers.clear)

    def test_without_a_key_the_record_is_dropped_and_no_client_is_created(self):
        with self.assertLogs("posthog", level="WARNING") as logs:
            self.logger.error("before PostHog is configured")
            self.logger.error("again")

        self.assertIsNone(posthog.default_client)
        self.assertEqual(len(logs.records), 1)

    def test_with_a_key_the_global_client_captures(self):
        posthog.api_key = FAKE_TEST_API_KEY
        with mock.patch.object(Client, "capture", return_value="uuid") as capture:
            self.logger.error("after PostHog is configured")

        self.assertIsNotNone(posthog.default_client)
        capture.assert_called_once()
        self.assertEqual(capture.call_args.args[0], "$exception")


if __name__ == "__main__":
    unittest.main()
