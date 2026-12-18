"""Shared AI span filtering logic and constants for OpenTelemetry integration."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from opentelemetry.sdk.trace import ReadableSpan

DEFAULT_HOST = "https://us.i.posthog.com"

AI_SPAN_PREFIXES = ("gen_ai.", "llm.", "ai.", "traceloop.")

# The PostHog AI OTLP endpoint rejects requests with more than 100 spans with a
# non-retryable HTTP 400, losing the whole batch.
_MAX_SPANS_PER_REQUEST = 100
# Capture reads at most 4,194,304 bytes of a decompressed OTel request; the rest of the
# budget is left for the resource and the parts of each span outside its attributes.
_REQUEST_BUDGET_BYTES = 3_900_000
_SPAN_ENVELOPE_BYTES = 1_000


def is_ai_span(span: "ReadableSpan") -> bool:
    """Check if a span is AI-related by examining its name and attribute keys.

    Matches spans whose name or any attribute key starts with one of the
    known AI semantic convention prefixes (gen_ai, llm, ai, traceloop).
    """
    name = span.name
    if any(name.startswith(prefix) for prefix in AI_SPAN_PREFIXES):
        return True

    attributes = span.attributes or {}
    for key in attributes:
        if any(key.startswith(prefix) for prefix in AI_SPAN_PREFIXES):
            return True

    return False
