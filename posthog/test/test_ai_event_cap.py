import asyncio
import json
import threading
import unittest
from typing import Callable, Optional
from unittest import mock
from urllib.parse import urlsplit

from parameterized import parameterized
from requests import Response
from requests.structures import CaseInsensitiveDict

from posthog._ai_content_removal import HEAVY_AI_PROPERTIES
from posthog.async_client import AsyncPosthog
from posthog.capture_send import _CAPTURE_AI_V1_PATH, CaptureError
from posthog.client import Client
from posthog.test.test_utils import TEST_API_KEY

_Answer = Callable[[list[dict]], Response]


def _response(status: int, body: Optional[dict], cap: Optional[str]) -> Response:
    response = Response()
    response.status_code = status
    response._content = json.dumps(body).encode() if body is not None else b""
    response.headers = CaseInsensitiveDict(
        {} if cap is None else {"posthog-max-event-bytes": cap}
    )
    return response


def ok(cap: Optional[str] = None) -> _Answer:
    return lambda events: _response(
        200, {"results": {e["uuid"]: {"result": "ok"} for e in events}}, cap
    )


def too_big(limit: int, size: int) -> _Answer:
    entry = {
        "result": "drop",
        "details": "ai_event_too_big",
        "limit": limit,
        "size": size,
    }
    return lambda events: _response(
        200, {"results": {e["uuid"]: entry for e in events}}, None
    )


def status(code: int, cap: Optional[str] = None) -> _Answer:
    return lambda events: _response(code, {"error": "refused"}, cap)


class _FakeCapture:
    """Stands in for capture's HTTP session: answers each post with the next
    scripted answer (``ok()`` once the script runs out) and records it."""

    def __init__(self, *answers: _Answer) -> None:
        self._answers = list(answers)
        self.requests: list[list[dict]] = []
        self.first_post_released = threading.Event()
        self.first_post_released.set()

    def post(self, url, data=None, **kwargs) -> Response:
        assert urlsplit(url).path == _CAPTURE_AI_V1_PATH
        self.first_post_released.wait(5)
        events = json.loads(data)["batch"]
        self.requests.append(events)
        answer = self._answers.pop(0) if self._answers else ok()
        return answer(events)


def content(size: int) -> dict:
    return {"$ai_model": "m", "$ai_input": "x" * size}


def has_content(event: dict) -> bool:
    return any(name in event["properties"] for name in HEAVY_AI_PROPERTIES)


class _Driver:
    """Drives one client mode through the public API: background queue,
    ``sync_mode``, or ``AsyncPosthog``."""

    def __init__(self, mode: str, **options) -> None:
        self.mode = mode
        self.on_error = mock.Mock()
        options = {
            "on_error": self.on_error,
            "flush_at": 1,
            "flush_interval": 0.05,
            **options,
        }
        if mode == "async":
            self._loop = asyncio.new_event_loop()
            self.client = AsyncPosthog(TEST_API_KEY, **options)
        else:
            self.client = Client(TEST_API_KEY, sync_mode=mode == "sync_mode", **options)

    def _run(self, awaitable):
        return self._loop.run_until_complete(awaitable)

    def capture_ai(self, properties: dict) -> Optional[str]:
        if self.mode == "async":

            async def capture():
                return self.client.capture_ai(
                    "$ai_generation", distinct_id="d", properties=properties
                )

            return self._run(capture())
        return self.client.capture_ai(
            "$ai_generation", distinct_id="d", properties=properties
        )

    def flush(self) -> None:
        if self.mode == "async":
            self._run(self.client.flush(timeout_seconds=10))
        else:
            self.client.flush()

    def close(self) -> None:
        if self.mode == "async":
            self._run(self.client.shutdown())
            self._loop.close()
        else:
            self.client.shutdown()

    def send(self, properties: dict) -> Optional[str]:
        uid = self.capture_ai(properties)
        self.flush()
        return uid


_ALL_MODES = [("background",), ("sync_mode",), ("async",)]
_QUEUED_MODES = [("background",), ("async",)]


class TestLearnedAiEventCap(unittest.TestCase):
    def _drive(self, fake: _FakeCapture, mode: str = "background", **options):
        patcher = mock.patch(
            "posthog.capture_send._get_capture_session", return_value=fake
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        sleep = mock.patch("posthog.capture_send.time.sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)
        driver = _Driver(mode, **options)
        self.addCleanup(driver.close)
        return driver

    @parameterized.expand(_ALL_MODES)
    def test_header_raises_the_limit(self, mode):
        fake = _FakeCapture(ok(cap="13000000"))
        driver = self._drive(fake, mode)

        driver.send(content(10))
        driver.send(content(12_500_000))

        self.assertEqual(len(fake.requests), 2)
        self.assertTrue(has_content(fake.requests[1][0]))

    @parameterized.expand(_ALL_MODES)
    def test_header_lowers_the_limit(self, mode):
        fake = _FakeCapture(ok(cap="5000000"))
        driver = self._drive(fake, mode)

        driver.send(content(10))
        driver.send(content(6_000_000))

        self.assertEqual(len(fake.requests), 2)
        self.assertFalse(has_content(fake.requests[1][0]))

    @parameterized.expand([(400,), (402,), (503,)])
    def test_header_on_error_status_updates_cap(self, code):
        fake = _FakeCapture(status(code, cap="5000000"))
        driver = self._drive(fake, max_retries=0)

        driver.send(content(10))
        error, batch = driver.on_error.call_args.args
        self.assertIsInstance(error, CaptureError)
        self.assertEqual(error.status, code)
        self.assertEqual(len(batch), 1)

        driver.send(content(6_000_000))

        self.assertEqual(len(fake.requests), 2)
        self.assertFalse(has_content(fake.requests[1][0]))
        driver.on_error.assert_called_once()

    @parameterized.expand(
        [
            ("empty", ""),
            ("unit_suffix", "12MB"),
            ("negative", "-1"),
            ("zero", "0"),
            ("below_floor", "999999"),
            ("over_ceiling", "48000001"),
            ("exponent", "1e7"),
            ("past_int_digit_limit", "9" * 5000),
            ("missing", None),
        ]
    )
    def test_unusable_header_keeps_the_learned_cap(self, _name, header):
        fake = _FakeCapture(ok(cap="5000000"), ok(cap=header))
        driver = self._drive(fake)

        driver.send(content(10))
        driver.send(content(10))
        driver.send(content(2_000_000))
        driver.send(content(6_000_000))

        self.assertEqual(len(fake.requests), 4)
        self.assertTrue(has_content(fake.requests[2][0]))
        self.assertFalse(has_content(fake.requests[3][0]))
        driver.on_error.assert_not_called()

    def test_option_below_learned_cap_wins(self):
        fake = _FakeCapture(ok(cap="12000000"))
        driver = self._drive(fake, capture_ai_max_event_bytes=2_000_000)

        driver.send(content(10))
        driver.send(content(3_000_000))

        self.assertFalse(has_content(fake.requests[1][0]))

    def test_option_above_learned_cap_applies_until_capture_reports_one(self):
        fake = _FakeCapture(ok(cap="12000000"), ok(cap="12000000"))
        driver = self._drive(fake, capture_ai_max_event_bytes=30_000_000)

        with self.assertLogs("posthog", level="WARNING") as logs:
            driver.send(content(20_000_000))
            driver.send(content(20_000_000))

        self.assertTrue(has_content(fake.requests[0][0]))
        self.assertFalse(has_content(fake.requests[1][0]))
        warnings = [line for line in logs.output if "30000000" in line]
        self.assertEqual(len(warnings), 1)
        self.assertIn("12000000", warnings[0])

    @parameterized.expand(_QUEUED_MODES)
    def test_queued_event_is_sized_against_a_newly_learned_cap(self, mode):
        fake = _FakeCapture(ok(cap="5000000"))
        fake.first_post_released.clear()
        driver = self._drive(fake, mode)

        driver.capture_ai(content(10))
        driver.capture_ai(content(6_000_000))
        fake.first_post_released.set()
        driver.flush()

        self.assertEqual(len(fake.requests), 2)
        self.assertFalse(has_content(fake.requests[1][0]))

    def test_carried_over_event_is_sized_against_a_newly_learned_cap(self):
        fake = _FakeCapture(ok(cap="5000000"))
        fake.first_post_released.clear()
        batch_limit = mock.patch("posthog._async_consumer.BATCH_SIZE_LIMIT", 1000)
        batch_limit.start()
        self.addCleanup(batch_limit.stop)
        driver = self._drive(fake, "async", flush_at=2)

        driver.capture_ai(content(10))
        driver.capture_ai(content(6_000_000))
        fake.first_post_released.set()
        driver.flush()

        self.assertEqual([len(request) for request in fake.requests], [1, 1])
        self.assertFalse(has_content(fake.requests[1][0]))

    @parameterized.expand(
        [(mode, max_retries) for (mode,) in _ALL_MODES for max_retries in (0, 3)]
    )
    def test_too_big_drop_is_resent_without_content(self, mode, max_retries):
        fake = _FakeCapture(too_big(limit=4_000_000, size=5_000_400))
        driver = self._drive(fake, mode, max_retries=max_retries)

        with self.assertLogs("posthog", level="WARNING") as logs:
            uid = driver.send(content(5_000_000))

        self.assertEqual([[e["uuid"] for e in r] for r in fake.requests], [[uid]] * 2)
        self.assertIn("4000000 bytes", "\n".join(logs.output))
        self.assertNotIn("xxxxxxxx", "\n".join(logs.output))
        first, resent = fake.requests[0][0], fake.requests[1][0]
        self.assertTrue(has_content(first))
        self.assertFalse(has_content(resent))
        self.assertEqual(
            resent["properties"]["$ai_content_removal_reason"], "event_too_large"
        )
        self.assertEqual(
            resent["properties"]["$ai_event_bytes_before_removal"],
            len(json.dumps(first["properties"]).encode()),
        )
        driver.on_error.assert_not_called()
        self.sleep.assert_not_called()

        driver.send(content(4_500_000))
        self.assertFalse(has_content(fake.requests[2][0]))

    def test_too_big_limit_below_floor_is_not_learned(self):
        fake = _FakeCapture(too_big(limit=999_999, size=5_000_400))
        driver = self._drive(fake)

        driver.send(content(5_000_000))
        driver.send(content(5_000_000))

        self.assertEqual(len(fake.requests), 3)
        self.assertFalse(has_content(fake.requests[1][0]))
        self.assertTrue(has_content(fake.requests[2][0]))

    def test_resent_event_refused_again_is_reported_dropped(self):
        fake = _FakeCapture(
            too_big(limit=4_000_000, size=5_000_400),
            too_big(limit=10, size=400),
        )
        driver = self._drive(fake)

        uid = driver.send(content(5_000_000))

        self.assertEqual([[e["uuid"] for e in r] for r in fake.requests], [[uid]] * 2)
        error = driver.on_error.call_args.args[0]
        self.assertEqual(error.drops, [(uid, "ai_event_too_big")])

    def test_too_big_drop_without_content_is_reported_dropped(self):
        fake = _FakeCapture(too_big(limit=10, size=400))
        driver = self._drive(fake)

        uid = driver.send({"$ai_model": "m"})

        self.assertEqual(len(fake.requests), 1)
        error = driver.on_error.call_args.args[0]
        self.assertEqual(error.drops, [(uid, "ai_event_too_big")])

    def test_too_big_drop_still_over_the_cap_without_content_is_reported_dropped(self):
        fake = _FakeCapture(too_big(limit=1_000_000, size=1_500_050))
        driver = self._drive(fake)

        uid = driver.send({"$ai_input": "x" * 10, "blob": "y" * 1_500_000})

        self.assertEqual(len(fake.requests), 1)
        error = driver.on_error.call_args.args[0]
        self.assertEqual(error.drops, [(uid, "ai_event_too_big")])

    @parameterized.expand(_ALL_MODES)
    def test_single_event_413_is_resent_without_content(self, mode):
        fake = _FakeCapture(status(413))
        driver = self._drive(fake, mode)

        uid = driver.send(content(1_000))

        self.assertEqual([[e["uuid"] for e in r] for r in fake.requests], [[uid]] * 2)
        self.assertFalse(has_content(fake.requests[1][0]))
        driver.on_error.assert_not_called()

    @parameterized.expand(
        [
            ("too_big", too_big(limit=4_000_000, size=5_000_400)),
            ("single_event_413", status(413)),
        ]
    )
    def test_size_resend_spends_no_retry(self, _name, refusal):
        fake = _FakeCapture(refusal, status(503), ok())
        driver = self._drive(fake, "sync_mode", max_retries=1)

        uid = driver.send(content(5_000_000))

        self.assertEqual([[e["uuid"] for e in r] for r in fake.requests], [[uid]] * 3)
        self.assertEqual(
            [has_content(r[0]) for r in fake.requests], [True, False, False]
        )
        self.sleep.assert_called_once()
        self.assertLessEqual(self.sleep.call_args.args[0], 0.125)
        driver.on_error.assert_not_called()

    def test_async_immediate_learns_the_cap_and_resends_a_too_big_event(self):
        fake = _FakeCapture(too_big(limit=4_000_000, size=5_000_400), ok(), ok())
        driver = self._drive(fake, "async")

        def send_immediate(properties: dict) -> Optional[str]:
            return driver._run(
                driver.client.capture_ai_immediate(
                    "$ai_generation", distinct_id="d", properties=properties
                )
            )

        refused = send_immediate(content(5_000_000))
        later = send_immediate(content(4_500_000))

        self.assertEqual(
            [[e["uuid"] for e in r] for r in fake.requests],
            [[refused], [refused], [later]],
        )
        self.assertEqual(
            [has_content(r[0]) for r in fake.requests], [True, False, False]
        )
        driver.on_error.assert_not_called()

    def test_fork_replaces_a_held_warning_lock_and_keeps_the_learned_cap(self):
        driver = self._drive(_FakeCapture(), capture_ai_max_event_bytes=30_000_000)
        cap = driver.client._ai_lane.size_limit
        held = cap._warn_lock
        held.acquire()
        try:
            driver.client._ai_lane.rebuild_after_fork(closed=False)
            self.assertIsNot(cap._warn_lock, held)
            cap.observe_cap(12_000_000)
            self.assertEqual(cap.limit(), 12_000_000)
        finally:
            held.release()

    def test_multi_event_413_is_reported_unchanged(self):
        fake = _FakeCapture(status(413))
        driver = self._drive(fake, flush_at=2, flush_interval=30)

        driver.capture_ai(content(1_000))
        driver.capture_ai(content(1_000))
        driver.flush()

        self.assertEqual([len(r) for r in fake.requests], [2])
        error, batch = driver.on_error.call_args.args
        self.assertEqual(error.status, 413)
        self.assertEqual(len(batch), 2)


if __name__ == "__main__":
    unittest.main()
