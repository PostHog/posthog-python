import json
import unittest

from opentelemetry.sdk.trace import ReadableSpan

import posthog
from posthog.client import Client
from unittest.mock import patch

from opentelemetry.sdk.trace.export import SpanExportResult

from posthog.ai.otel.exporter import PostHogTraceExporter
from posthog.test.ai.otel.conftest import (
    IMAGE_BASE64,
    blob_content,
    make_readable_span,
    make_span,
    media_span,
)


class TestPostHogTraceExporter(unittest.TestCase):
    @patch("posthog.ai.otel.exporter.OTLPSpanExporter")
    def test_configures_exporter_with_correct_endpoint(self, mock_otlp_cls):
        PostHogTraceExporter(api_key="phc_test123")
        mock_otlp_cls.assert_called_once_with(
            endpoint="https://us.i.posthog.com/i/v0/ai/otel",
            headers={"Authorization": "Bearer phc_test123"},
        )

    @patch("posthog.ai.otel.exporter.OTLPSpanExporter")
    def test_configures_custom_host(self, mock_otlp_cls):
        PostHogTraceExporter(api_key="phc_test", host="https://eu.i.posthog.com")
        mock_otlp_cls.assert_called_once_with(
            endpoint="https://eu.i.posthog.com/i/v0/ai/otel",
            headers={"Authorization": "Bearer phc_test"},
        )

    @patch("posthog.ai.otel.exporter.OTLPSpanExporter")
    def test_exports_ai_spans(self, mock_otlp_cls):
        exporter = PostHogTraceExporter(api_key="phc_test")
        inner = mock_otlp_cls.return_value
        inner.export.return_value = SpanExportResult.SUCCESS

        spans = [make_span("gen_ai.chat"), make_span("llm.call")]
        result = exporter.export(spans)

        self.assertEqual(result, SpanExportResult.SUCCESS)
        inner.export.assert_called_once_with(spans)

    @patch("posthog.ai.otel.exporter.OTLPSpanExporter")
    def test_filters_out_non_ai_spans(self, mock_otlp_cls):
        exporter = PostHogTraceExporter(api_key="phc_test")
        inner = mock_otlp_cls.return_value
        inner.export.return_value = SpanExportResult.SUCCESS

        ai_span = make_span("gen_ai.chat")
        http_span = make_span("http.request")
        result = exporter.export([ai_span, http_span])

        self.assertEqual(result, SpanExportResult.SUCCESS)
        inner.export.assert_called_once_with([ai_span])

    @patch("posthog.ai.otel.exporter.OTLPSpanExporter")
    def test_returns_success_when_no_ai_spans(self, mock_otlp_cls):
        exporter = PostHogTraceExporter(api_key="phc_test")
        inner = mock_otlp_cls.return_value

        result = exporter.export([make_span("http.request"), make_span("db.query")])

        self.assertEqual(result, SpanExportResult.SUCCESS)
        inner.export.assert_not_called()

    @patch("posthog.ai.otel.exporter.OTLPSpanExporter")
    def test_returns_success_for_empty_batch(self, mock_otlp_cls):
        exporter = PostHogTraceExporter(api_key="phc_test")
        inner = mock_otlp_cls.return_value

        result = exporter.export([])

        self.assertEqual(result, SpanExportResult.SUCCESS)
        inner.export.assert_not_called()

    @patch("posthog.ai.otel.exporter.OTLPSpanExporter")
    def test_exports_spans_with_ai_attributes(self, mock_otlp_cls):
        exporter = PostHogTraceExporter(api_key="phc_test")
        inner = mock_otlp_cls.return_value
        inner.export.return_value = SpanExportResult.SUCCESS

        span = make_span("http.request", {"gen_ai.system": "openai"})
        result = exporter.export([span])

        self.assertEqual(result, SpanExportResult.SUCCESS)
        inner.export.assert_called_once_with([span])

    @patch("posthog.ai.otel.exporter.OTLPSpanExporter")
    def test_splits_exports_within_endpoint_limit(self, mock_otlp_cls):
        exporter = PostHogTraceExporter(api_key="phc_test")
        inner = mock_otlp_cls.return_value
        inner.export.return_value = SpanExportResult.SUCCESS

        spans = [make_span(f"gen_ai.chat.{i}") for i in range(250)]
        result = exporter.export(spans)

        self.assertEqual(result, SpanExportResult.SUCCESS)
        batches = [call.args[0] for call in inner.export.call_args_list]
        self.assertEqual([len(batch) for batch in batches], [100, 100, 50])
        self.assertEqual([span for batch in batches for span in batch], spans)

    @patch("posthog.ai.otel.exporter.OTLPSpanExporter")
    def test_stops_at_first_failed_chunk(self, mock_otlp_cls):
        exporter = PostHogTraceExporter(api_key="phc_test")
        inner = mock_otlp_cls.return_value
        inner.export.side_effect = [
            SpanExportResult.SUCCESS,
            SpanExportResult.FAILURE,
            SpanExportResult.SUCCESS,
        ]

        spans = [make_span(f"gen_ai.chat.{i}") for i in range(250)]
        result = exporter.export(spans)

        self.assertEqual(result, SpanExportResult.FAILURE)
        self.assertEqual(inner.export.call_count, 2)

    @patch("posthog.ai.otel.exporter.OTLPSpanExporter")
    def test_shutdown_delegates(self, mock_otlp_cls):
        exporter = PostHogTraceExporter(api_key="phc_test")
        inner = mock_otlp_cls.return_value

        exporter.shutdown()
        inner.shutdown.assert_called_once()

    @patch("posthog.ai.otel.exporter.OTLPSpanExporter")
    def test_force_flush_delegates(self, mock_otlp_cls):
        exporter = PostHogTraceExporter(api_key="phc_test")
        inner = mock_otlp_cls.return_value

        for result in (True, False):
            with self.subTest(result=result):
                inner.force_flush.reset_mock()
                inner.force_flush.return_value = result
                self.assertIs(exporter.force_flush(timeout_millis=5000), result)
                inner.force_flush.assert_called_once_with(5000)


def large_span(name="chat"):
    return ReadableSpan(
        name=name,
        attributes={
            "gen_ai.request.model": "claude-sonnet-4-6",
            "gen_ai.input.messages": "lorem ipsum " * 350_000,
        },
    )


class TestPostHogTraceExporterMediaAndSize(unittest.TestCase):
    def setUp(self):
        self._module_value = posthog.enable_full_ai_capture
        posthog.enable_full_ai_capture = None

    def tearDown(self):
        posthog.enable_full_ai_capture = self._module_value

    def _export(self, spans, **kwargs):
        with patch("posthog.ai.otel.exporter.OTLPSpanExporter") as mock_otlp_cls:
            inner = mock_otlp_cls.return_value
            inner.export.return_value = SpanExportResult.SUCCESS
            result = PostHogTraceExporter(api_key="phc_test", **kwargs).export(spans)
        self.assertEqual(result, SpanExportResult.SUCCESS)
        return [call.args[0] for call in inner.export.call_args_list]

    def test_sends_media_when_full_ai_capture_is_unset(self):
        requests = self._export([media_span()])

        self.assertEqual(blob_content(requests[0][0]), IMAGE_BASE64)

    def test_removes_media_when_full_ai_capture_is_explicitly_off(self):
        client = Client("phc_test", send=False, enable_full_ai_capture=False)

        requests = self._export([media_span()], client=client)

        self.assertEqual(blob_content(requests[0][0]), "[base64 image redacted]")

    def test_removes_content_of_a_span_too_large_for_one_request(self):
        exported = self._export([large_span()])[0][0]

        self.assertNotIn("gen_ai.input.messages", exported.attributes)
        self.assertEqual(
            exported.attributes["$ai_content_removal_reason"], "event_too_large"
        )

    def test_privacy_mode_strips_without_marking_the_span_too_large(self):
        exported = self._export([large_span()], privacy_mode=True)[0][0]

        self.assertNotIn("gen_ai.input.messages", exported.attributes)
        self.assertNotIn("$ai_content_removal_reason", exported.attributes)

    def test_packs_requests_by_bytes(self):
        spans = [
            ReadableSpan(
                name=f"chat{i}", attributes={"gen_ai.input.messages": "A" * 1_500_000}
            )
            for i in range(3)
        ]

        self.assertEqual([len(r) for r in self._export(spans)], [2, 1])

    def test_drops_a_span_still_too_large_and_sends_the_others(self):
        spans = [
            make_readable_span({"gen_ai.input.messages": "hi"}, "gen_ai.before"),
            make_readable_span(
                {"custom.attribute": "lorem ipsum " * 450_000}, "gen_ai.oversized"
            ),
            make_readable_span({"gen_ai.input.messages": "hi"}, "gen_ai.after"),
        ]

        exported = [span.name for request in self._export(spans) for span in request]

        self.assertEqual(exported, ["gen_ai.before", "gen_ai.after"])

    def test_removes_media_before_checking_the_size(self):
        image = {
            "type": "blob",
            "modality": "image",
            "mime_type": "image/png",
            "content": "A" * 4_100_000,
        }
        text = {"type": "text", "content": "Evaluate this chart."}
        span = make_readable_span(
            {
                "gen_ai.input.messages": json.dumps(
                    [{"role": "user", "parts": [image, text]}]
                )
            }
        )
        client = Client("phc_test", send=False, enable_full_ai_capture=False)

        exported = self._export([span], client=client)[0][0]

        self.assertNotIn("$ai_content_removal_reason", exported.attributes)
        parts = json.loads(exported.attributes["gen_ai.input.messages"])[0]["parts"]
        self.assertEqual(parts[1], text)

    def test_privacy_mode_replaces_media_outside_the_privacy_list(self):
        span = make_readable_span(
            {"custom.avatar": "data:image/png;base64," + IMAGE_BASE64}, "gen_ai.chat"
        )

        exported = self._export([span], privacy_mode=True)[0][0]

        self.assertEqual(
            exported.attributes["custom.avatar"], "[base64 image redacted]"
        )
