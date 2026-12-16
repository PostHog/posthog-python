import json
import unittest

from opentelemetry.sdk.trace import Event

import posthog
from posthog.ai.otel._media import _otel_media_redaction_enabled, _without_media_span
from posthog.async_client import AsyncClient
from posthog.client import Client
from posthog.test.ai.otel.conftest import (
    IMAGE_BASE64,
    MESSAGES,
    TEXT_PART,
    make_readable_span as make_span,
)


class TestOtelMediaRedactionEnabled(unittest.TestCase):
    def setUp(self):
        self._module_value = posthog.enable_full_ai_capture
        self._default_client = posthog.default_client

    def tearDown(self):
        posthog.enable_full_ai_capture = self._module_value
        posthog.default_client = self._default_client

    def test_client_flag(self):
        cases = [
            ({}, False),
            ({"enable_full_ai_capture": True}, False),
            ({"enable_full_ai_capture": False}, True),
            ({"_use_ai_lane": True}, False),
        ]
        for kwargs, expected in cases:
            with self.subTest(kwargs=kwargs):
                client = Client("phc_test", send=False, **kwargs)
                self.assertIs(_otel_media_redaction_enabled(client), expected)

    def test_async_client_flag(self):
        self.assertIs(_otel_media_redaction_enabled(AsyncClient("phc_test")), False)
        self.assertIs(
            _otel_media_redaction_enabled(
                AsyncClient("phc_test", enable_full_ai_capture=False)
            ),
            True,
        )

    def test_client_flag_turned_on_after_construction(self):
        client = Client("phc_test", send=False, enable_full_ai_capture=False)
        client.enable_full_ai_capture = True

        self.assertIs(_otel_media_redaction_enabled(client), False)

    def test_client_flag_turned_off_after_construction(self):
        client = Client("phc_test", send=False, enable_full_ai_capture=True)
        client.enable_full_ai_capture = False

        self.assertIs(_otel_media_redaction_enabled(client), True)

    def test_public_flag_stays_a_bool(self):
        self.assertIs(Client("phc_test", send=False).enable_full_ai_capture, False)
        self.assertIs(
            Client(
                "phc_test", send=False, enable_full_ai_capture=True
            ).enable_full_ai_capture,
            True,
        )

    def test_module_flag_without_a_client(self):
        posthog.enable_full_ai_capture = None
        self.assertIs(_otel_media_redaction_enabled(None), False)
        posthog.enable_full_ai_capture = False
        self.assertIs(_otel_media_redaction_enabled(None), True)

    def test_default_client_follows_an_explicit_module_flag(self):
        posthog.default_client = None
        posthog.enable_full_ai_capture = False
        posthog.setup()
        self.assertIs(_otel_media_redaction_enabled(posthog.default_client), True)


class TestWithoutMediaSpan(unittest.TestCase):
    def test_replaces_an_otel_blob_part_and_keeps_text(self):
        out = _without_media_span(make_span({"gen_ai.input.messages": MESSAGES}))

        parts = json.loads(out.attributes["gen_ai.input.messages"])[0]["parts"]
        self.assertEqual(parts[0]["content"], "[base64 image redacted]")
        self.assertEqual(parts[1], TEXT_PART)

    def test_replaces_a_data_url_in_a_plain_attribute(self):
        out = _without_media_span(
            make_span({"gen_ai.prompt": "data:image/png;base64," + IMAGE_BASE64})
        )

        self.assertEqual(out.attributes["gen_ai.prompt"], "[base64 image redacted]")

    def test_replaces_media_in_span_events(self):
        event = Event("gen_ai.user.message", {"content": MESSAGES})

        out = _without_media_span(make_span({}, events=[event]))

        self.assertNotIn(IMAGE_BASE64, out.events[0].attributes["content"])

    def test_names_the_modality_of_a_blob_part_without_a_mime_type(self):
        audio = {"type": "blob", "modality": "audio", "content": IMAGE_BASE64}
        messages = json.dumps([{"role": "user", "parts": [audio]}])

        out = _without_media_span(make_span({"gen_ai.input.messages": messages}))

        parts = json.loads(out.attributes["gen_ai.input.messages"])[0]["parts"]
        self.assertEqual(parts[0]["content"], "[base64 audio redacted]")

    def test_replaces_a_small_blob_part(self):
        tiny = {
            "type": "blob",
            "modality": "image",
            "mime_type": "image/png",
            "content": "iVBORw0KGgoAAAANSUhEUg==",
        }
        messages = json.dumps([{"role": "user", "parts": [tiny]}])

        out = _without_media_span(make_span({"gen_ai.input.messages": messages}))

        parts = json.loads(out.attributes["gen_ai.input.messages"])[0]["parts"]
        self.assertEqual(parts[0]["content"], "[base64 image redacted]")

    def test_returns_a_span_without_media_unchanged(self):
        span = make_span({"gen_ai.input.messages": json.dumps([TEXT_PART])})

        self.assertIs(_without_media_span(span), span)
