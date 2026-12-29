"""Sync-neutral output accumulation for Gemini streams."""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..types import FormattedContentItem, FormattedMessage
from .gemini_converter import (
    _candidate_stop_reason,
    _extract_content_by_candidate,
    _indexed_candidates,
    format_gemini_streaming_output,
)


@dataclass
class _GeminiStreamOutput:
    """Accumulates the output of a Gemini stream, one candidate at a time.

    With ``candidate_count > 1`` the chunks interleave the candidates, each named
    by its ``index``, so their content is kept apart until the stream ends.
    """

    stop_reason: Optional[str] = None
    _content: Dict[int, List[FormattedContentItem]] = field(default_factory=dict)

    def process_chunk(self, chunk: Any) -> None:
        for index, blocks in _extract_content_by_candidate(chunk).items():
            self._content.setdefault(index, []).extend(blocks)

        # Like a complete response, the stop reason is the first candidate's.
        for index, candidate in _indexed_candidates(chunk):
            if index == 0:
                self.stop_reason = _candidate_stop_reason(candidate) or self.stop_reason

    def formatted_output(self) -> List[FormattedMessage]:
        """One message per candidate in index order, the shape a complete
        response is captured with."""
        if not self._content:
            return format_gemini_streaming_output([])
        return [
            message
            for index in sorted(self._content)
            for message in format_gemini_streaming_output(self._content[index])
        ]
