"""Copies of OpenTelemetry spans with replaced attributes, for export to PostHog."""

from typing import Optional, Sequence

from opentelemetry.attributes import BoundedAttributes
from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.sdk.util import BoundedList
from opentelemetry.trace.status import Status
from opentelemetry.util.types import Attributes


def _replace_attributes(
    span: ReadableSpan,
    attributes: Attributes,
    events: Sequence[Event],
    status: Optional[Status] = None,
) -> ReadableSpan:
    """Return a copy of ``span`` with new attributes and events, everything else kept."""
    # Older OTLP encoders read `.dropped` from these collections, so plain dicts and
    # lists break export.
    bounded_attributes = BoundedAttributes(attributes=attributes)
    bounded_events = BoundedList.from_seq(None, events)
    links = BoundedList.from_seq(None, span.links)
    bounded_attributes.dropped = span.dropped_attributes
    bounded_events.dropped = span.dropped_events
    links.dropped = span.dropped_links
    return ReadableSpan(
        name=span.name,
        context=span.get_span_context(),
        parent=span.parent,
        resource=span.resource,
        attributes=bounded_attributes,
        events=bounded_events,
        links=links,
        kind=span.kind,
        status=status if status is not None else span.status,
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )
