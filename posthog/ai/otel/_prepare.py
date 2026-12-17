"""Prepares AI spans for export to PostHog."""

import logging
from typing import List, Sequence

from opentelemetry.sdk.trace import ReadableSpan

from ._privacy import _redact_span
from ._size import _fit_span

log = logging.getLogger("posthog")


def _prepared_spans(
    spans: Sequence[ReadableSpan], privacy_mode: bool
) -> List[ReadableSpan]:
    """
    Apply privacy mode, credential redaction and the per-request size limit to
    each span, dropping only a span whose preparation fails rather than
    leaking it.
    """
    prepared = []
    for span in spans:
        try:
            fitted = _fit_span(_redact_span(span, privacy_mode))
            if fitted is not None:
                prepared.append(fitted)
        except Exception:
            log.debug("Failed to prepare span, dropping it", exc_info=True)
    return prepared
