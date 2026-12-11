import asyncio
import os
import unittest
import uuid
from unittest.mock import patch

import posthog
from posthog import AsyncPosthog, new_context, tag
from posthog._ai_trace_sample_rate import (
    AI_TRACE_SAMPLE_RATE_ENV_VAR,
    _should_sample_ai_trace,
)
from posthog.async_client import AsyncClient
from posthog.capture_send import _CAPTURE_AI_V1_PATH, _CAPTURE_V1_PATH
from posthog.client import Client
from posthog.feature_flags import _hash
from posthog.test.capture_helpers import (
    patch_async_capture_send,
    patch_capture_send,
    record_sync_capture_sends,
    sent_batch,
)


class TestAiTraceSampleRate(unittest.TestCase):
    def setUp(self):
        super().setUp()
        self._orig_env = os.environ.get(AI_TRACE_SAMPLE_RATE_ENV_VAR)
        os.environ.pop(AI_TRACE_SAMPLE_RATE_ENV_VAR, None)

    def tearDown(self):
        if self._orig_env is not None:
            os.environ[AI_TRACE_SAMPLE_RATE_ENV_VAR] = self._orig_env
        else:
            os.environ.pop(AI_TRACE_SAMPLE_RATE_ENV_VAR, None)
        super().tearDown()

    def _create_client(self, **kwargs) -> Client:
        defaults = {"sync_mode": True}
        defaults.update(kwargs)
        client = Client("test_key", **defaults)
        self.addCleanup(client.shutdown)
        return client

    def test_hash_matches_flag_bucketing_and_handles_surrogates(self):
        # Matches _hash("ai_trace", trace_id) < rate across ASCII, UUID, and UTF-8
        for text in (
            "",
            "trace-0",
            "trace-uuid-12345",
            "550e8400-e29b-41d4-a716-446655440000",
            "tracé-🚀",
        ):
            expected_score = _hash("ai_trace", text)
            self.assertEqual(
                _should_sample_ai_trace(text, expected_score + 1e-12), True
            )
            self.assertEqual(
                _should_sample_ai_trace(text, max(0.0, expected_score - 1e-12)), False
            )

        # Lone surrogates are replaced with U+FFFD (matching JS TextEncoder) instead of raising
        surrogate_id = "trace-\ud800-id"
        replacement_id = "trace-\ufffd-id"
        score = _hash("ai_trace", replacement_id)
        self.assertTrue(_should_sample_ai_trace(surrogate_id, score + 1e-12))
        self.assertFalse(_should_sample_ai_trace(surrogate_id, max(0.0, score - 1e-12)))

        # Sequential IDs distribute cleanly without clustering under SHA-1
        kept_100 = sum(
            1 for i in range(100) if _should_sample_ai_trace(f"trace-{i}", 0.1)
        )
        self.assertGreater(kept_100, 0)
        self.assertLess(kept_100, 25)

        kept_1000 = sum(
            1 for i in range(1000) if _should_sample_ai_trace(f"trace-{i}", 0.1)
        )
        self.assertGreater(kept_1000, 70)
        self.assertLess(kept_1000, 130)

    def test_should_sample_ai_trace_extremes(self):
        # Rate 0.0 always drops
        self.assertFalse(_should_sample_ai_trace("any-trace-id", 0.0))
        # Rate 1.0 always keeps
        self.assertTrue(_should_sample_ai_trace("any-trace-id", 1.0))

    def test_sample_rate_precedence_kwarg_over_env(self):
        with patch.dict(os.environ, {AI_TRACE_SAMPLE_RATE_ENV_VAR: "0.2"}):
            # Kwarg wins over env var
            client = self._create_client(ai_trace_sample_rate=0.5)
            self.assertEqual(client.ai_trace_sample_rate, 0.5)

            # Env var used when kwarg is None
            client_env = self._create_client()
            self.assertEqual(client_env.ai_trace_sample_rate, 0.2)

        # Default is None when neither is provided
        client_default = self._create_client()
        self.assertIsNone(client_default.ai_trace_sample_rate)

    def test_out_of_range_and_invalid_values_ignored(self):
        # Negative rate ignored with warning
        with self.assertLogs("posthog", level="WARNING") as cm:
            client = self._create_client(ai_trace_sample_rate=-0.1)
            self.assertIsNone(client.ai_trace_sample_rate)
            self.assertTrue(any("out of range" in msg for msg in cm.output))

        # Greater than 1.0 ignored with warning
        with self.assertLogs("posthog", level="WARNING") as cm:
            client = self._create_client(ai_trace_sample_rate=1.5)
            self.assertIsNone(client.ai_trace_sample_rate)
            self.assertTrue(any("out of range" in msg for msg in cm.output))

        # Boolean values (subclass of int) rejected with warning
        with self.assertLogs("posthog", level="WARNING") as cm:
            client = self._create_client(ai_trace_sample_rate=True)
            self.assertIsNone(client.ai_trace_sample_rate)
            self.assertTrue(
                any("Invalid ai_trace_sample_rate" in msg for msg in cm.output)
            )

        # Invalid env var string ignored with warning
        with patch.dict(os.environ, {AI_TRACE_SAMPLE_RATE_ENV_VAR: "not_a_float"}):
            with self.assertLogs("posthog", level="WARNING") as cm:
                client = self._create_client()
                self.assertIsNone(client.ai_trace_sample_rate)
                self.assertTrue(
                    any(
                        "Invalid POSTHOG_AI_TRACE_SAMPLE_RATE" in msg
                        for msg in cm.output
                    )
                )

        # Blank env var ignored silently without warning
        with patch.dict(os.environ, {AI_TRACE_SAMPLE_RATE_ENV_VAR: "   "}):
            with self.assertNoLogs("posthog", level="WARNING"):
                client = self._create_client()
                self.assertIsNone(client.ai_trace_sample_rate)

        # Non-numeric untyped object falls back cleanly with warning
        with self.assertLogs("posthog", level="WARNING") as cm:
            client = self._create_client(ai_trace_sample_rate=[])
            self.assertIsNone(client.ai_trace_sample_rate)
            self.assertTrue(
                any("Invalid ai_trace_sample_rate" in msg for msg in cm.output)
            )

    def test_nan_and_inf_values_rejected_with_warning(self):
        # float("nan") kwarg must be rejected with warning
        with self.assertLogs("posthog", level="WARNING") as cm:
            client = self._create_client(ai_trace_sample_rate=float("nan"))
            self.assertIsNone(client.ai_trace_sample_rate)
            self.assertTrue(any("out of range" in msg for msg in cm.output))

        # "nan" in env var must be rejected with warning
        with patch.dict(os.environ, {AI_TRACE_SAMPLE_RATE_ENV_VAR: "nan"}):
            with self.assertLogs("posthog", level="WARNING") as cm:
                client = self._create_client()
                self.assertIsNone(client.ai_trace_sample_rate)
                self.assertTrue(any("out of range" in msg for msg in cm.output))

        # "NaN" with whitespace in env var
        with patch.dict(os.environ, {AI_TRACE_SAMPLE_RATE_ENV_VAR: "  NaN  "}):
            with self.assertLogs("posthog", level="WARNING") as cm:
                client = self._create_client()
                self.assertIsNone(client.ai_trace_sample_rate)
                self.assertTrue(any("out of range" in msg for msg in cm.output))

        # "inf" and "-inf" rejected with warning
        for inf_val in ("inf", "-inf"):
            with patch.dict(os.environ, {AI_TRACE_SAMPLE_RATE_ENV_VAR: inf_val}):
                with self.assertLogs("posthog", level="WARNING") as cm:
                    client = self._create_client()
                    self.assertIsNone(client.ai_trace_sample_rate)
                    self.assertTrue(any("out of range" in msg for msg in cm.output))

    def test_overflow_integer_does_not_crash(self):
        # Huge integer that overflows float conversion does not crash Client.__init__
        with self.assertLogs("posthog", level="WARNING") as cm:
            client = self._create_client(ai_trace_sample_rate=10**1000)
            self.assertIsNone(client.ai_trace_sample_rate)
            self.assertTrue(
                any("Invalid ai_trace_sample_rate" in msg for msg in cm.output)
            )

    def test_non_ai_events_never_sampled(self):
        captured = record_sync_capture_sends(self)
        client = self._create_client(ai_trace_sample_rate=0.0)

        # Non-$ai_* events must not be dropped even at sample rate 0.0
        ret1 = client.capture(
            "$pageview",
            distinct_id="user-1",
            properties={
                "$current_url": "https://posthog.com",
                "$ai_trace_id": "trace-1",
            },
        )
        ret2 = client.capture(
            "custom_event",
            distinct_id="user-1",
            properties={"some_key": "val", "$ai_trace_id": "trace-1"},
        )

        self.assertIsNotNone(ret1)
        self.assertIsNotNone(ret2)
        self.assertEqual(len(captured), 2)
        self.assertNotIn("$ai_trace_sample_rate", captured[0].get("properties", {}))
        self.assertNotIn("$ai_trace_sample_rate", captured[1].get("properties", {}))

    def test_ai_events_without_trace_id_are_kept(self):
        captured = record_sync_capture_sends(self)
        client = self._create_client(ai_trace_sample_rate=0.0)

        # $ai_* event without $ai_trace_id is kept
        ret = client.capture(
            "$ai_generation", distinct_id="user-1", properties={"model": "gpt-4o"}
        )

        self.assertIsNotNone(ret)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["event"], "$ai_generation")
        self.assertNotIn("$ai_trace_sample_rate", captured[0].get("properties", {}))

    def test_blank_or_whitespace_trace_id_is_kept(self):
        captured = record_sync_capture_sends(self)
        client = self._create_client(ai_trace_sample_rate=0.0)

        # Blank string trace id is treated as missing and kept
        ret = client.capture(
            "$ai_generation", distinct_id="user-1", properties={"$ai_trace_id": "   "}
        )

        self.assertIsNotNone(ret)
        self.assertEqual(len(captured), 1)
        self.assertNotIn("$ai_trace_sample_rate", captured[0].get("properties", {}))

    def test_non_string_trace_ids_are_not_sampled(self):
        captured = record_sync_capture_sends(self)
        client = self._create_client(ai_trace_sample_rate=0.0)

        # Non-string trace ids (0, 1.0, True) avoid cross-SDK stringification drift and are kept
        for non_str_id in (0, 1.0, True):
            ret = client.capture(
                "$ai_generation",
                distinct_id="user-1",
                properties={"$ai_trace_id": non_str_id},
            )
            self.assertIsNotNone(ret)

        self.assertEqual(len(captured), 3)
        for ev in captured:
            self.assertNotIn("$ai_trace_sample_rate", ev.get("properties", {}))

    def test_lone_surrogate_trace_id_sampled_without_raising(self):
        captured = record_sync_capture_sends(self)
        client = self._create_client(ai_trace_sample_rate=0.0)

        ret = client.capture_ai(
            "$ai_generation",
            distinct_id="user-1",
            properties={"$ai_trace_id": "trace-\ud800-bad"},
        )
        self.assertIsNone(ret)
        self.assertEqual(len(captured), 0)

    def test_capture_ai_return_values_and_sample_rate_tag(self):
        captured = record_sync_capture_sends(self)
        # Find trace ids for keep and drop at 0.5
        kept_trace_id = next(
            f"trace-{i}"
            for i in range(100)
            if _should_sample_ai_trace(f"trace-{i}", 0.5)
        )
        dropped_trace_id = next(
            f"trace-{i}"
            for i in range(100)
            if not _should_sample_ai_trace(f"trace-{i}", 0.5)
        )

        client = self._create_client(ai_trace_sample_rate=0.5)

        # Kept trace returns UUID string and attaches sample rate
        uuid_kept = client.capture_ai(
            "$ai_generation",
            distinct_id="user-1",
            properties={"$ai_trace_id": kept_trace_id},
        )
        self.assertIsInstance(uuid_kept, str)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["properties"]["$ai_trace_sample_rate"], 0.5)

        # Dropped trace returns None
        captured.clear()
        uuid_dropped = client.capture_ai(
            "$ai_generation",
            distinct_id="user-1",
            properties={"$ai_trace_id": dropped_trace_id},
        )
        self.assertIsNone(uuid_dropped)
        self.assertEqual(len(captured), 0)

    def test_ai_trace_sampling_drops_and_keeps_whole_traces(self):
        kept_trace_id = next(
            f"trace-cohort-{i}"
            for i in range(100)
            if _should_sample_ai_trace(f"trace-cohort-{i}", 0.5)
        )
        dropped_trace_id = next(
            f"trace-cohort-{i}"
            for i in range(100)
            if not _should_sample_ai_trace(f"trace-cohort-{i}", 0.5)
        )

        captured = record_sync_capture_sends(self)
        client = self._create_client(ai_trace_sample_rate=0.5)

        # Emit multiple events for the kept trace — all must be kept with rate property
        client.capture(
            "$ai_generation",
            distinct_id="user-1",
            properties={"$ai_trace_id": kept_trace_id, "step": 1},
        )
        client.capture(
            "$ai_span",
            distinct_id="user-1",
            properties={"$ai_trace_id": kept_trace_id, "step": 2},
        )

        self.assertEqual(len(captured), 2)
        for event in captured:
            self.assertEqual(event["properties"]["$ai_trace_id"], kept_trace_id)
            self.assertEqual(event["properties"]["$ai_trace_sample_rate"], 0.5)

        # Emit multiple events for the dropped trace — all must be dropped
        captured.clear()
        client.capture(
            "$ai_generation",
            distinct_id="user-1",
            properties={"$ai_trace_id": dropped_trace_id, "step": 1},
        )
        client.capture(
            "$ai_span",
            distinct_id="user-1",
            properties={"$ai_trace_id": dropped_trace_id, "step": 2},
        )

        self.assertEqual(len(captured), 0)

    def test_before_send_sees_only_kept_events_with_sample_rate(self):
        dropped_trace_id = next(
            f"trace-bs-{i}"
            for i in range(100)
            if not _should_sample_ai_trace(f"trace-bs-{i}", 0.5)
        )
        kept_trace_id = next(
            f"trace-bs-{i}"
            for i in range(100)
            if _should_sample_ai_trace(f"trace-bs-{i}", 0.5)
        )

        before_send_calls = []

        def my_before_send(event):
            before_send_calls.append(event)
            return event

        record_sync_capture_sends(self)
        client = self._create_client(
            ai_trace_sample_rate=0.5,
            before_send=my_before_send,
        )

        # Dropped trace must never reach before_send
        client.capture(
            "$ai_generation",
            distinct_id="user-1",
            properties={"$ai_trace_id": dropped_trace_id},
        )
        self.assertEqual(len(before_send_calls), 0)

        # Kept trace reaches before_send and already carries $ai_trace_sample_rate
        client.capture(
            "$ai_generation",
            distinct_id="user-1",
            properties={"$ai_trace_id": kept_trace_id},
        )
        self.assertEqual(len(before_send_calls), 1)
        self.assertEqual(
            before_send_calls[0]["properties"]["$ai_trace_sample_rate"], 0.5
        )

    def test_rate_one_means_no_sampling(self):
        captured = record_sync_capture_sends(self)
        client = self._create_client(ai_trace_sample_rate=1.0)

        client.capture(
            "$ai_generation",
            distinct_id="user-1",
            properties={"$ai_trace_id": "any-trace-id"},
        )
        self.assertEqual(len(captured), 1)
        self.assertNotIn("$ai_trace_sample_rate", captured[0].get("properties", {}))

    def test_async_client_sampling_parity(self):
        async def run_async():
            # 1. AsyncClient with rate=0.0 drops traced $ai_* events
            async with AsyncClient(
                "phc_test", send=False, ai_trace_sample_rate=0.0
            ) as client_zero:
                res_drop = client_zero.capture_ai(
                    "$ai_generation",
                    distinct_id="user-1",
                    properties={"$ai_trace_id": "trace-1"},
                )
                self.assertIsNone(res_drop)

                res_imm_drop = await client_zero.capture_ai_immediate(
                    "$ai_generation",
                    distinct_id="user-1",
                    properties={"$ai_trace_id": "trace-1"},
                )
                self.assertIsNone(res_imm_drop)

            # 2. AsyncClient honors POSTHOG_AI_TRACE_SAMPLE_RATE env var
            with patch.dict(os.environ, {AI_TRACE_SAMPLE_RATE_ENV_VAR: "0.0"}):
                async with AsyncClient("phc_test", send=False) as client_env:
                    self.assertEqual(client_env.ai_trace_sample_rate, 0.0)
                    res_env_drop = client_env.capture_ai(
                        "$ai_generation",
                        distinct_id="user-1",
                        properties={"$ai_trace_id": "trace-1"},
                    )
                    self.assertIsNone(res_env_drop)

            # 3. AsyncClient with rate=1.0 keeps events and returns UUID
            async with AsyncClient(
                "phc_test", send=False, ai_trace_sample_rate=1.0
            ) as client_one:
                res_keep = client_one.capture_ai(
                    "$ai_generation",
                    distinct_id="user-1",
                    properties={"$ai_trace_id": "trace-1"},
                )
                self.assertIsInstance(res_keep, str)

        asyncio.run(run_async())

    def test_multi_item_positive_control_fixture(self):
        """Verifies item order, parity, and trace-level sampling across heterogeneous events."""
        captured = record_sync_capture_sends(self)
        client = self._create_client(ai_trace_sample_rate=0.5)

        kept_trace_id = next(
            f"ctrl-trace-{i}"
            for i in range(100)
            if _should_sample_ai_trace(f"ctrl-trace-{i}", 0.5)
        )
        dropped_trace_id = next(
            f"ctrl-trace-{i}"
            for i in range(100)
            if not _should_sample_ai_trace(f"ctrl-trace-{i}", 0.5)
        )

        test_events = [
            (
                "custom_login",
                "user-1",
                {"$ai_trace_id": dropped_trace_id},
            ),  # Non-AI, kept
            ("$ai_generation", "user-1", {"$ai_trace_id": kept_trace_id}),  # AI kept
            (
                "$ai_generation",
                "user-2",
                {"$ai_trace_id": dropped_trace_id},
            ),  # AI dropped
            ("$ai_metric", "user-3", {}),  # AI without trace id, kept
            ("$pageview", "user-4", {"$current_url": "/docs"}),  # Non-AI, kept
        ]

        results = []
        for ev, uid, props in test_events:
            ret = client.capture(ev, distinct_id=uid, properties=props)
            results.append((ev, ret is not None))

        self.assertEqual(
            results,
            [
                ("custom_login", True),
                ("$ai_generation", True),
                ("$ai_generation", False),
                ("$ai_metric", True),
                ("$pageview", True),
            ],
        )

        # Captured list preserves exact relative order of admitted events
        self.assertEqual(len(captured), 4)
        self.assertEqual(
            [e["event"] for e in captured],
            ["custom_login", "$ai_generation", "$ai_metric", "$pageview"],
        )
        self.assertEqual(captured[1]["properties"]["$ai_trace_sample_rate"], 0.5)
        self.assertNotIn("$ai_trace_sample_rate", captured[0].get("properties", {}))
        self.assertNotIn("$ai_trace_sample_rate", captured[2].get("properties", {}))
        self.assertNotIn("$ai_trace_sample_rate", captured[3].get("properties", {}))

    def test_uuid_trace_id_matches_string_sampling(self):
        kept_uuid = next(
            uuid.UUID(int=i)
            for i in range(1, 200)
            if _should_sample_ai_trace(str(uuid.UUID(int=i)), 0.5)
        )
        dropped_uuid = next(
            uuid.UUID(int=i)
            for i in range(1, 200)
            if not _should_sample_ai_trace(str(uuid.UUID(int=i)), 0.5)
        )

        captured = record_sync_capture_sends(self)
        client = self._create_client(ai_trace_sample_rate=0.5)

        ret_kept = client.capture_ai(
            "$ai_generation",
            distinct_id="user-1",
            properties={"$ai_trace_id": kept_uuid},
        )
        ret_dropped = client.capture_ai(
            "$ai_generation",
            distinct_id="user-1",
            properties={"$ai_trace_id": dropped_uuid},
        )

        self.assertIsInstance(ret_kept, str)
        self.assertIsNone(ret_dropped)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["properties"]["$ai_trace_id"], str(kept_uuid))
        self.assertEqual(captured[0]["properties"]["$ai_trace_sample_rate"], 0.5)

        async def run_async():
            async with AsyncPosthog(
                "phc_test", send=False, ai_trace_sample_rate=0.5
            ) as aclient:
                async_kept = aclient.capture_ai(
                    "$ai_generation",
                    distinct_id="user-1",
                    properties={"$ai_trace_id": kept_uuid},
                )
                async_dropped = await aclient.capture_ai_immediate(
                    "$ai_generation",
                    distinct_id="user-1",
                    properties={"$ai_trace_id": dropped_uuid},
                )
                self.assertIsInstance(async_kept, str)
                self.assertIsNone(async_dropped)

        asyncio.run(run_async())

    def test_queued_sync_client_sampling_and_flush(self):
        kept_trace_id = next(
            f"queued-{i}"
            for i in range(100)
            if _should_sample_ai_trace(f"queued-{i}", 0.5)
        )
        dropped_trace_id = next(
            f"queued-{i}"
            for i in range(100)
            if not _should_sample_ai_trace(f"queued-{i}", 0.5)
        )

        with patch_capture_send("consumer") as mock_post:
            client = self._create_client(
                sync_mode=False, flush_interval=30, ai_trace_sample_rate=0.5
            )
            r1 = client.capture_ai(
                "$ai_generation",
                distinct_id="user-1",
                properties={"$ai_trace_id": kept_trace_id, "step": 1},
            )
            r2 = client.capture_ai(
                "$ai_generation",
                distinct_id="user-2",
                properties={"$ai_trace_id": dropped_trace_id, "step": 2},
            )
            r3 = client.capture_ai(
                "$ai_span",
                distinct_id="user-1",
                properties={"$ai_trace_id": kept_trace_id, "step": 3},
            )
            r4 = client.capture(
                "$pageview",
                distinct_id="user-3",
                properties={"$ai_trace_id": dropped_trace_id},
            )
            client.flush()

        self.assertIsInstance(r1, str)
        self.assertIsNone(r2)
        self.assertIsInstance(r3, str)
        self.assertIsInstance(r4, str)

        by_path: dict[str, list[dict]] = {}
        for index, call in enumerate(mock_post.call_args_list):
            by_path.setdefault(call.kwargs["path"], []).extend(
                sent_batch(mock_post, index)
            )

        self.assertEqual(set(by_path), {_CAPTURE_AI_V1_PATH, _CAPTURE_V1_PATH})
        ai_events = by_path[_CAPTURE_AI_V1_PATH]
        analytics_events = by_path[_CAPTURE_V1_PATH]
        self.assertEqual(
            [e["event"] for e in ai_events],
            ["$ai_generation", "$ai_span"],
        )
        self.assertEqual(ai_events[0]["properties"]["$ai_trace_sample_rate"], 0.5)
        self.assertEqual(ai_events[1]["properties"]["$ai_trace_sample_rate"], 0.5)
        self.assertEqual([e["event"] for e in analytics_events], ["$pageview"])
        self.assertNotIn(
            "$ai_trace_sample_rate", analytics_events[0].get("properties", {})
        )

    def test_async_client_send_context_tags_super_properties_and_before_send(self):
        kept_trace_id = next(
            f"async-trace-{i}"
            for i in range(100)
            if _should_sample_ai_trace(f"async-trace-{i}", 0.5)
        )
        dropped_trace_id = next(
            f"async-trace-{i}"
            for i in range(100)
            if not _should_sample_ai_trace(f"async-trace-{i}", 0.5)
        )

        async def run_async():
            before_send_seen = []
            batches = []

            def before_send_hook(event):
                before_send_seen.append(
                    (
                        event["event"],
                        event["properties"].get("$ai_trace_id"),
                        event["properties"].get("$ai_trace_sample_rate"),
                    )
                )
                return event

            async def send_batch(api_key, host, batch, **kwargs):
                batches.append(batch)

            with patch_async_capture_send(side_effect=send_batch):
                async with AsyncPosthog(
                    "phc_test",
                    ai_trace_sample_rate=0.5,
                    flush_interval=30,
                    before_send=before_send_hook,
                    super_properties={"$ai_trace_id": kept_trace_id},
                ) as client:
                    # Super property trace kept across queued and immediate capture
                    ret_super_q = client.capture_ai(
                        "$ai_generation", distinct_id="u-super-q"
                    )
                    ret_super_i = await client.capture_ai_immediate(
                        "$ai_span", distinct_id="u-super-i"
                    )

                    # Context tag overrides super_properties (dropped vs kept)
                    with new_context():
                        tag("$ai_trace_id", dropped_trace_id)
                        ret_ctx_drop_q = client.capture_ai(
                            "$ai_generation", distinct_id="u-ctx-drop-q"
                        )
                        ret_ctx_drop_i = await client.capture_ai_immediate(
                            "$ai_span", distinct_id="u-ctx-drop-i"
                        )

                    # Direct event property overrides context tag
                    with new_context():
                        tag("$ai_trace_id", dropped_trace_id)
                        ret_explicit_keep = client.capture_ai(
                            "$ai_generation",
                            distinct_id="u-override",
                            properties={"$ai_trace_id": kept_trace_id},
                        )

                    await client.flush(timeout_seconds=1)

                # Rate 0.0 drops context tags and super_properties, but explicit None overrides both
                sent_zero = []

                async def send_zero(api_key, host, batch, **kwargs):
                    sent_zero.extend(batch)

                with patch_async_capture_send(side_effect=send_zero):
                    async with AsyncPosthog(
                        "phc_test",
                        ai_trace_sample_rate=0.0,
                        flush_interval=30,
                        super_properties={"$ai_trace_id": "trace-from-super"},
                    ) as zero_client:
                        with new_context():
                            tag("$ai_trace_id", "trace-from-context")
                            zero_ctx_q = zero_client.capture_ai(
                                "$ai_generation", distinct_id="user-1"
                            )
                            zero_ctx_i = await zero_client.capture_ai_immediate(
                                "$ai_generation", distinct_id="user-1"
                            )
                            zero_none_override = zero_client.capture_ai(
                                "$ai_generation",
                                distinct_id="user-2",
                                properties={"$ai_trace_id": None},
                            )
                        zero_super = zero_client.capture_ai(
                            "$ai_generation", distinct_id="user-3"
                        )
                        await zero_client.flush(timeout_seconds=1)

            self.assertIsInstance(ret_super_q, str)
            self.assertIsInstance(ret_super_i, str)
            self.assertIsNone(ret_ctx_drop_q)
            self.assertIsNone(ret_ctx_drop_i)
            self.assertIsInstance(ret_explicit_keep, str)

            delivered = [ev for batch in batches for ev in batch]
            self.assertEqual(
                before_send_seen,
                [
                    ("$ai_span", kept_trace_id, 0.5),
                    ("$ai_generation", kept_trace_id, 0.5),
                    ("$ai_generation", kept_trace_id, 0.5),
                ],
            )
            self.assertEqual(
                [ev["distinct_id"] for ev in delivered],
                ["u-super-i", "u-super-q", "u-override"],
            )
            for ev in delivered:
                self.assertEqual(ev["properties"]["$ai_trace_id"], kept_trace_id)
                self.assertEqual(ev["properties"]["$ai_trace_sample_rate"], 0.5)

            self.assertIsNone(zero_ctx_q)
            self.assertIsNone(zero_ctx_i)
            self.assertIsInstance(zero_none_override, str)
            self.assertIsNone(zero_super)
            self.assertEqual(len(sent_zero), 1)
            self.assertIsNone(sent_zero[0]["properties"]["$ai_trace_id"])
            self.assertNotIn("$ai_trace_sample_rate", sent_zero[0]["properties"])

        asyncio.run(run_async())

    def test_sync_client_context_tags_and_super_properties(self):
        captured = record_sync_capture_sends(self)
        client = self._create_client(
            ai_trace_sample_rate=0.0,
            super_properties={"$ai_trace_id": "trace-from-super"},
        )

        # Trace id from super_properties is dropped at rate 0.0
        ret_super = client.capture_ai("$ai_generation", distinct_id="user-1")
        self.assertIsNone(ret_super)

        # Trace id from context tag() is dropped at rate 0.0
        with new_context():
            tag("$ai_trace_id", "trace-from-context")
            ret_ctx = client.capture_ai("$ai_generation", distinct_id="user-2")
            self.assertIsNone(ret_ctx)

            # Explicit None overrides both context tag and super_properties
            ret_none = client.capture_ai(
                "$ai_generation",
                distinct_id="user-3",
                properties={"$ai_trace_id": None},
            )
            self.assertIsInstance(ret_none, str)

        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["distinct_id"], "user-3")
        self.assertIsNone(captured[0]["properties"]["$ai_trace_id"])
        self.assertNotIn("$ai_trace_sample_rate", captured[0]["properties"])

    def test_dropped_trace_skips_send_feature_flags_evaluation(self):
        captured = record_sync_capture_sends(self)
        client = self._create_client(
            ai_trace_sample_rate=0.0,
            super_properties={"$ai_trace_id": "trace-from-super"},
        )

        with (
            patch.object(client, "get_feature_variants") as remote_flags,
            patch.object(client, "get_all_flags") as local_flags,
        ):
            ret_call = client.capture_ai(
                "$ai_generation",
                distinct_id="user-1",
                properties={"$ai_trace_id": "trace-1"},
                send_feature_flags=True,
            )
            ret_super = client.capture(
                "$ai_span", distinct_id="user-1", send_feature_flags=True
            )
            with new_context():
                tag("$ai_trace_id", "trace-from-context")
                ret_ctx = client.capture_ai(
                    "$ai_generation", distinct_id="user-1", send_feature_flags=True
                )

        self.assertEqual([ret_call, ret_super, ret_ctx], [None, None, None])
        remote_flags.assert_not_called()
        local_flags.assert_not_called()
        self.assertEqual(captured, [])

    def test_module_level_ai_trace_sample_rate_setup(self):
        orig_client = posthog.default_client
        orig_api_key = posthog.api_key
        orig_sync_mode = posthog.sync_mode
        orig_rate = posthog.ai_trace_sample_rate

        def restore_module_state():
            if (
                posthog.default_client is not None
                and posthog.default_client is not orig_client
            ):
                posthog.default_client.shutdown()
            posthog.default_client = orig_client
            posthog.api_key = orig_api_key
            posthog.sync_mode = orig_sync_mode
            posthog.ai_trace_sample_rate = orig_rate

        self.addCleanup(restore_module_state)

        record_sync_capture_sends(self)
        posthog.default_client = None
        posthog.api_key = "test_key"
        posthog.sync_mode = True
        posthog.ai_trace_sample_rate = 0.0

        ret_dropped = posthog.capture_ai(
            "$ai_generation",
            distinct_id="user-1",
            properties={"$ai_trace_id": "trace-module-1"},
        )
        self.assertIsNone(ret_dropped)
        self.assertEqual(posthog.setup().ai_trace_sample_rate, 0.0)
