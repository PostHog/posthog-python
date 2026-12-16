import json
import unittest
from unittest.mock import MagicMock

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.sdk.trace.export import SpanExportResult

from posthog.test.ai.otel.conftest import make_readable_span
from posthog.ai.otel._size import (
    _PackingExporter,
    _export_packed,
    _fit_span,
    _pack_spans,
    _span_bytes,
)

METADATA = {
    "gen_ai.request.model": "claude-sonnet-4-6",
    "gen_ai.usage.input_tokens": 1240,
}


def span_with_messages(messages, name="chat"):
    return make_readable_span({**METADATA, "gen_ai.input.messages": messages}, name)


class TestFitSpan(unittest.TestCase):
    def test_leaves_a_span_that_fits_one_request_untouched(self):
        span = span_with_messages("A" * 1_000_000)

        self.assertIs(_fit_span(span), span)

    def test_removes_content_of_a_span_too_large_and_keeps_metadata(self):
        span = span_with_messages("A" * 4_000_000)

        out = _fit_span(span)

        self.assertNotIn("gen_ai.input.messages", out.attributes)
        self.assertEqual(out.attributes["gen_ai.request.model"], "claude-sonnet-4-6")
        self.assertEqual(out.attributes["gen_ai.usage.input_tokens"], 1240)
        self.assertEqual(
            out.attributes["$ai_content_removal_reason"], "event_too_large"
        )
        self.assertEqual(
            out.attributes["$ai_event_bytes_before_removal"], _span_bytes(span)
        )

    def test_logs_a_warning_when_removing_content(self):
        with self.assertLogs("posthog", level="WARNING"):
            _fit_span(span_with_messages("A" * 4_000_000))

    def test_drops_a_span_still_too_large_once_its_content_is_removed(self):
        span = make_readable_span({**METADATA, "custom.attribute": "A" * 5_000_000})

        with self.assertLogs("posthog", level="WARNING"):
            self.assertIsNone(_fit_span(span))

    def test_counts_the_protobuf_encoding_of_array_elements(self):
        span = make_readable_span({f"k{i}": [0.5] * 100 for i in range(1_000)})

        self.assertGreaterEqual(_span_bytes(span), 1_000 * 100 * 11)

    def test_keeps_embeddings_that_fit_one_request(self):
        span = make_readable_span(
            {
                f"embedding.embeddings.{i}.embedding.vector": [0.5] * 3_072
                for i in range(90)
            }
        )

        self.assertIs(_fit_span(span), span)

    def test_counts_the_resource_the_span_is_sent_with(self):
        span = ReadableSpan(
            name="chat",
            attributes={**METADATA, "gen_ai.input.messages": "A" * 3_700_000},
            resource=Resource({"service.instance.metadata": "B" * 400_000}),
        )

        out = _fit_span(span)

        self.assertEqual(
            out.attributes["$ai_content_removal_reason"], "event_too_large"
        )

    def test_counts_the_encoding_of_each_span_event(self):
        span = make_readable_span({}, events=[Event("log", {}) for _ in range(128)])

        self.assertGreaterEqual(_span_bytes(span), 128 * 20)

    def test_removes_tool_definitions_along_with_the_content(self):
        tools = json.dumps(
            [{"type": "function", "name": "lookup", "description": "A" * 4_500_000}]
        )
        span = make_readable_span({**METADATA, "gen_ai.tool.definitions": tools})

        out = _fit_span(span)

        self.assertNotIn("gen_ai.tool.definitions", out.attributes)
        self.assertEqual(out.attributes["gen_ai.request.model"], "claude-sonnet-4-6")

    def test_counts_multi_byte_text_in_utf8_bytes(self):
        out = _fit_span(span_with_messages("表" * 1_400_000))

        self.assertEqual(
            out.attributes["$ai_content_removal_reason"], "event_too_large"
        )


class TestPackSpans(unittest.TestCase):
    def test_caps_a_request_at_100_spans(self):
        spans = [span_with_messages("hi", f"s{i}") for i in range(250)]

        self.assertEqual([len(c) for c in _pack_spans(spans)], [100, 100, 50])

    def test_starts_a_new_request_before_the_byte_budget_is_exceeded(self):
        spans = [span_with_messages("A" * 1_500_000, f"s{i}") for i in range(3)]

        self.assertEqual([len(c) for c in _pack_spans(spans)], [2, 1])

    def test_counts_a_resource_once_per_request(self):
        resource = Resource({"service.instance.metadata": "B" * 1_000_000})
        spans = [
            ReadableSpan(
                name=f"s{i}",
                attributes={"gen_ai.input.messages": "A" * 1_600_000},
                resource=resource,
            )
            for i in range(2)
        ]

        self.assertEqual([len(c) for c in _pack_spans(spans)], [1, 1])

    def test_sends_a_span_over_the_budget_alone_and_keeps_the_order(self):
        before = span_with_messages("hi", "before")
        oversized = make_readable_span(
            {"custom.attribute": "A" * 5_000_000}, "oversized"
        )
        after = span_with_messages("hi", "after")

        self.assertEqual(
            _pack_spans([before, oversized, after]), [[before], [oversized], [after]]
        )


class TestExportPacked(unittest.TestCase):
    def setUp(self):
        self.spans = [span_with_messages("A" * 1_500_000, f"s{i}") for i in range(5)]

    def test_exports_every_request_in_order(self):
        inner = MagicMock()
        inner.export.return_value = SpanExportResult.SUCCESS

        self.assertEqual(_export_packed(inner, self.spans), SpanExportResult.SUCCESS)
        self.assertEqual(
            [call.args[0] for call in inner.export.call_args_list],
            [self.spans[0:2], self.spans[2:4], self.spans[4:5]],
        )

    def test_stops_at_the_first_failed_request(self):
        inner = MagicMock()
        inner.export.side_effect = [SpanExportResult.SUCCESS, SpanExportResult.FAILURE]

        self.assertEqual(_export_packed(inner, self.spans), SpanExportResult.FAILURE)
        self.assertEqual(inner.export.call_count, 2)

    def test_packing_exporter_delegates(self):
        inner = MagicMock()
        inner.export.return_value = SpanExportResult.SUCCESS
        exporter = _PackingExporter(inner)

        self.assertEqual(exporter.export(self.spans), SpanExportResult.SUCCESS)
        self.assertEqual(inner.export.call_count, 3)
        exporter.force_flush(1000)
        inner.force_flush.assert_called_once_with(1000)
        exporter.shutdown()
        inner.shutdown.assert_called_once_with()
