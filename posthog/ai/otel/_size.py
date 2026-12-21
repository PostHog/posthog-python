"""Keeps every OpenTelemetry request to PostHog within capture's OTel body limit."""

import logging
from typing import List, Optional, Sequence, Set

from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.util.types import Attributes

from ..._ai_content_removal import (
    BYTES_BEFORE_REMOVAL_PROPERTY,
    CONTENT_REMOVAL_REASON_PROPERTY,
    EVENT_TOO_LARGE,
    log_content_removed,
)
from ._privacy import _is_tool_definition_attribute, _without_content_span
from ._span_copy import _replace_attributes
from .spans import _MAX_SPANS_PER_REQUEST, _REQUEST_BUDGET_BYTES, _SPAN_ENVELOPE_BYTES

log = logging.getLogger("posthog")

# Protobuf framing: each attribute is a KeyValue wrapping an AnyValue, each array
# element its own AnyValue (a double is 8 bytes plus tags), and each event carries
# its timestamp and name.
_ATTRIBUTE_OVERHEAD_BYTES = 10
_ELEMENT_OVERHEAD_BYTES = 4
_SCALAR_BYTES = 11
# A negative int64 is a 10-byte varint.
_INT_ELEMENT_BYTES = 13
_BOOL_ELEMENT_BYTES = 4
_EVENT_OVERHEAD_BYTES = 20
# Trace id, span id, flags and their tags.
_LINK_OVERHEAD_BYTES = 40


def _value_bytes(value: object) -> int:
    if isinstance(value, str):
        # The encoder keeps a lone surrogate as an invalid string, so it must not fail the count.
        return len(value.encode("utf-8", "surrogatepass"))
    if isinstance(value, (list, tuple)):
        return sum(_element_bytes(item) for item in value)
    return _SCALAR_BYTES


def _element_bytes(item: object) -> int:
    if isinstance(item, str):
        return _ELEMENT_OVERHEAD_BYTES + _value_bytes(item)
    if isinstance(item, bool):
        return _BOOL_ELEMENT_BYTES
    if isinstance(item, int):
        return _INT_ELEMENT_BYTES
    return _SCALAR_BYTES


def _attribute_bytes(attributes: Optional[Attributes]) -> int:
    return sum(
        _ATTRIBUTE_OVERHEAD_BYTES + len(key.encode("utf-8")) + _value_bytes(value)
        for key, value in (attributes or {}).items()
    )


def _span_bytes(span: ReadableSpan) -> int:
    return (
        _SPAN_ENVELOPE_BYTES
        + _value_bytes(span.name or "")
        + _value_bytes(span.status.description or "")
        + _attribute_bytes(span.attributes)
        + sum(
            _EVENT_OVERHEAD_BYTES
            + _value_bytes(event.name or "")
            + _attribute_bytes(event.attributes)
            for event in span.events
        )
        + sum(
            _LINK_OVERHEAD_BYTES + _attribute_bytes(link.attributes)
            for link in span.links
        )
        + _scope_bytes(span)
    )


# Counted for every span, which overstates a scope shared within a request.
def _scope_bytes(span: ReadableSpan) -> int:
    scope = span.instrumentation_scope
    if scope is None:
        return 0
    return (
        _value_bytes(scope.name or "")
        + _value_bytes(scope.version or "")
        + _value_bytes(scope.schema_url or "")
        + _attribute_bytes(scope.attributes)
    )


# The exporter sends each resource once per request, alongside its spans.
def _resource_bytes(span: ReadableSpan) -> int:
    return _attribute_bytes(span.resource.attributes) if span.resource else 0


def _fit_span(span: ReadableSpan) -> Optional[ReadableSpan]:
    """
    Return ``span``, or ``span`` without its content when it is too large for one
    request, or None when even that is too large.
    """
    budget = _REQUEST_BUDGET_BYTES - _resource_bytes(span)
    size = _span_bytes(span)
    if size <= budget:
        return span
    stripped = _without_content_span(span)
    kept = {
        key: value
        for key, value in (stripped.attributes or {}).items()
        if not _is_tool_definition_attribute(key)
    }
    fitted = _replace_attributes(
        stripped,
        {
            **kept,
            CONTENT_REMOVAL_REASON_PROPERTY: EVENT_TOO_LARGE,
            BYTES_BEFORE_REMOVAL_PROPERTY: size,
        },
        stripped.events,
    )
    fitted_size = _span_bytes(fitted)
    if fitted_size > budget:
        log.warning(
            "Span %s (%d bytes without its content, with its resource) exceeds the %d-byte request limit, dropping it.",
            span.name,
            fitted_size + _REQUEST_BUDGET_BYTES - budget,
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
    chunk_resources: Set[int] = set()
    for span in spans:
        new_resource = id(span.resource) not in chunk_resources
        size = _span_bytes(span) + (_resource_bytes(span) if new_resource else 0)
        if chunk and (
            len(chunk) >= _MAX_SPANS_PER_REQUEST
            or chunk_bytes + size > _REQUEST_BUDGET_BYTES
        ):
            chunks.append(chunk)
            chunk, chunk_resources = [], set()
            chunk_bytes = 0 if new_resource else _resource_bytes(span)
        chunk.append(span)
        chunk_resources.add(id(span.resource))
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
