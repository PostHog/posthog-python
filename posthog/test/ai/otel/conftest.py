import json
from unittest.mock import MagicMock

from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.trace import SpanContext

IMAGE_BASE64 = "iVBORw0KGgo" + "A" * 30_000
IMAGE_PART = {
    "type": "blob",
    "modality": "image",
    "mime_type": "image/png",
    "content": IMAGE_BASE64,
}
TEXT_PART = {"type": "text", "content": "Evaluate this chart."}
MESSAGES = json.dumps([{"role": "user", "parts": [IMAGE_PART, TEXT_PART]}])


def make_span(name: str = "test", attributes: dict | None = None) -> MagicMock:
    span = MagicMock()
    span.name = name
    span.attributes = attributes or {}
    return span


def make_readable_span(attributes, name: str = "chat", events=()) -> ReadableSpan:
    return ReadableSpan(
        name=name,
        context=SpanContext(trace_id=1, span_id=1, is_remote=False),
        attributes=attributes,
        events=list(events),
    )


def media_span() -> ReadableSpan:
    return make_readable_span({"gen_ai.input.messages": MESSAGES})


def blob_content(span: ReadableSpan):
    return json.loads(span.attributes["gen_ai.input.messages"])[0]["parts"][0][
        "content"
    ]
