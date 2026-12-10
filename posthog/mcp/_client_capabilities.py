"""``$mcp_client_capabilities``: the optional capabilities a request declares.

MCP revision 2026-07-28 has no handshake, so a client declares its capabilities
on every request, in ``_meta["io.modelcontextprotocol/clientCapabilities"]``.
The event records the declaration as a sorted array of tokens built from the
object's keys, never its values, so every SDK sends the same array for the same
request and nothing the client wrote as a value reaches PostHog.

The value is read from the request that produced the event and nowhere else: not
from ``initialize``'s ``params.capabilities``, not from a session token, and not
from state kept on the server instance, which serves many clients at once.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from ._model_parameters import request_meta_from_context
from .request_headers import _request_context

__all__ = [
    "CLIENT_CAPABILITIES_META_KEY",
    "client_capabilities_from_meta",
    "client_capability_tokens",
    "stamp_client_capabilities",
]

CLIENT_CAPABILITIES_META_KEY = "io.modelcontextprotocol/clientCapabilities"

_MAX_TOKEN_LENGTH = 128
_MAX_TOKENS = 32


def client_capability_tokens(capabilities: Any) -> Optional[List[str]]:
    """The tokens ``capabilities`` declares, or ``None`` when it is not an object.

    A top-level key whose value is an object is a token, and so is
    ``<key>.<child>`` for each of its keys whose value is an object. Nothing
    deeper is read. An empty ``elicitation`` object also declares
    ``elicitation.form``, since the revision reads it as form mode. Tokens over
    128 code points are left out; the rest are sorted by code point, deduplicated,
    and capped at 32. An object that yields no token gives ``[]``."""
    if not isinstance(capabilities, dict):
        return None
    try:
        tokens = set()
        for key, value in capabilities.items():
            if not _is_name(key) or not isinstance(value, dict):
                continue
            if key == "elicitation" and not value:
                tokens.add("elicitation.form")
            # Lengths are checked before a token is built: a long key repeated
            # in every child token would cost far more memory than the request.
            # A key too long to be a token has no child short enough either.
            if len(key) > _MAX_TOKEN_LENGTH:
                continue
            tokens.add(key)
            room = _MAX_TOKEN_LENGTH - len(key) - 1
            for child, child_value in value.items():
                if (
                    _is_name(child)
                    and len(child) <= room
                    and isinstance(child_value, dict)
                ):
                    tokens.add(f"{key}.{child}")
        # Python compares str by code point, which is the order the spec asks for.
        return sorted(tokens)[:_MAX_TOKENS]
    except Exception:  # noqa: BLE001 - a hostile _meta must never break a request
        return None


def _is_name(key: Any) -> bool:
    return isinstance(key, str) and key != ""


def client_capabilities_from_meta(meta: Any) -> Optional[List[str]]:
    """The tokens a request's raw ``_meta`` declares, or ``None`` without the key.
    Never raises, whatever a manual caller passes."""
    if not isinstance(meta, dict):
        return None
    try:
        capabilities = meta.get(CLIENT_CAPABILITIES_META_KEY)
    except Exception:  # noqa: BLE001 - a hostile mapping must never break a capture
        return None
    return client_capability_tokens(capabilities)


def stamp_client_capabilities(event: Dict[str, Any], extra: Any) -> None:
    """Set ``client_capabilities`` on the event being built for this request.

    Reads the raw ``_meta`` of the request context under ``extra["ctx"]``. A
    request the SDK sees without a request context (the ``initialize`` an mcp 1.x
    HTTP server answers in its session layer) gets none: the SDK never parses the
    transport's body to find it. Writes only to the event, a per-request object,
    so no request's declaration reaches another's event. Never raises."""
    try:
        tokens = client_capabilities_from_meta(
            request_meta_from_context(_request_context(extra))
        )
    except Exception:  # noqa: BLE001 - analytics must never break a request
        return
    if tokens is not None:
        event["client_capabilities"] = tokens
