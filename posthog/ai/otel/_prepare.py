"""Prepares AI spans for export to PostHog."""

import logging
from typing import List, Sequence

from opentelemetry.sdk.trace import ReadableSpan

from ._media import _without_media_span
from ._privacy import _redact_span
from ._size import _fit_span

log = logging.getLogger("posthog")


def _prepared_spans(
    spans: Sequence[ReadableSpan], privacy_mode: bool, redact_media: bool
) -> List[ReadableSpan]:
    """
    Apply privacy mode, credential and media redaction and the per-request size
    limit to each span, dropping only a span whose preparation fails rather than
    leaking it.
    """
    prepared = []
    for span in spans:
        try:
            redacted = _redact_span(span, privacy_mode)
            if redact_media and not privacy_mode:
                redacted = _without_media_span(redacted)
            fitted = _fit_span(redacted)
            if fitted is not None:
                prepared.append(fitted)
        except Exception:
            log.debug("Failed to prepare span, dropping it", exc_info=True)
    return prepared
