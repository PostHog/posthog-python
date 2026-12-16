"""Keeps every OpenTelemetry request to PostHog within capture's OTel body limit."""

import logging
from typing import List, Optional, Sequence

from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.util.types import Attributes

from ..._ai_content_removal import (
    BYTES_BEFORE_REMOVAL_PROPERTY,
    CONTENT_REMOVAL_REASON_PROPERTY,
    EVENT_TOO_LARGE,
    log_content_removed,
)
from ._privacy import _without_content_span
from ._span_copy import _replace_attributes
from .spans import _MAX_SPANS_PER_REQUEST, _REQUEST_BUDGET_BYTES, _SPAN_ENVELOPE_BYTES

log = logging.getLogger("posthog")

# Protobuf framing: each attribute is a KeyValue wrapping an AnyValue, and each array
# element its own AnyValue; a double takes 8 bytes plus its tag.
_ATTRIBUTE_OVERHEAD_BYTES = 10
_ELEMENT_OVERHEAD_BYTES = 4
_SCALAR_BYTES = 11


def _value_bytes(value: object) -> int:
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    if isinstance(value, (list, tuple)):
        return sum(_ELEMENT_OVERHEAD_BYTES + _value_bytes(item) for item in value)
    return _SCALAR_BYTES


def _attribute_bytes(attributes: Optional[Attributes]) -> int:
    return sum(
        _ATTRIBUTE_OVERHEAD_BYTES + len(key.encode("utf-8")) + _value_bytes(value)
        for key, value in (attributes or {}).items()
    )


def _span_bytes(span: ReadableSpan) -> int:
    return (
        _SPAN_ENVELOPE_BYTES
        + _attribute_bytes(span.attributes)
        + sum(_attribute_bytes(event.attributes) for event in span.events)
    )


def _fit_span(span: ReadableSpan) -> Optional[ReadableSpan]:
    """
    Return ``span``, or ``span`` without its content when it is too large for one
    request, or None when even that is too large.
    """
    size = _span_bytes(span)
    if size <= _REQUEST_BUDGET_BYTES:
        return span
    stripped = _without_content_span(span)
    fitted = _replace_attributes(
        stripped,
        {
            **dict(stripped.attributes or {}),
            CONTENT_REMOVAL_REASON_PROPERTY: EVENT_TOO_LARGE,
            BYTES_BEFORE_REMOVAL_PROPERTY: size,
        },
        stripped.events,
    )
    fitted_size = _span_bytes(fitted)
    if fitted_size > _REQUEST_BUDGET_BYTES:
        log.warning(
            "Span %s (%d bytes without its content) exceeds the %d-byte request limit, dropping it.",
            span.name,
            fitted_size,
            _REQUEST_BUDGET_BYTES,
        )
        return None
    log_content_removed(
        log, {"event": span.name}, size, fitted_size, _REQUEST_BUDGET_BYTES
    )
    return fitted


def _pack_spans(spans: Sequence[ReadableSpan]) -> List[List[ReadableSpan]]:
    """Split spans, in order, into requests within the span cap and the byte budget."""
    chunks: List[List[ReadableSpan]] = []
    chunk: List[ReadableSpan] = []
    chunk_bytes = 0
    for span in spans:
        size = _span_bytes(span)
        if chunk and (
            len(chunk) >= _MAX_SPANS_PER_REQUEST
            or chunk_bytes + size > _REQUEST_BUDGET_BYTES
        ):
            chunks.append(chunk)
            chunk, chunk_bytes = [], 0
        chunk.append(span)
        chunk_bytes += size
    if chunk:
        chunks.append(chunk)
    return chunks


def _export_packed(
    exporter: SpanExporter, spans: Sequence[ReadableSpan]
) -> SpanExportResult:
    for chunk in _pack_spans(spans):
        result = exporter.export(chunk)
        if result != SpanExportResult.SUCCESS:
            return result
    return SpanExportResult.SUCCESS


class _PackingExporter(SpanExporter):
    """Sends each batch in requests that fit capture's OTel limits."""

    def __init__(self, inner: SpanExporter):
        self._inner = inner

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        return _export_packed(self._inner, spans)

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._inner.force_flush(timeout_millis)
