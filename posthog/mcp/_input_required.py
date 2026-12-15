"""``input_required`` rounds from the 2026-07-28 revision.

A tool that needs more input, such as a confirmation form, answers
``tools/call`` with an ``InputRequiredResult`` and runs when the client retries
with the answers. The round is not a tool call. The SDK records it as
``$mcp_input_required``, and the retry that completes the call is the one
``$mcp_tool_call``.
"""

from typing import Any, Dict, List, Optional, Tuple

INPUT_REQUIRED_ERROR_TYPE = "input_required"
LEGACY_INPUT_REQUIRED_MESSAGE = (
    "The tool asked for more input, which a client on a protocol revision "
    "before 2026-07-28 cannot receive"
)

_INPUT_REQUIRED_RESULT_TYPE = "input_required"
_FIRST_INPUT_REQUIRED_REVISION = "2026-07-28"
_MAX_METHODS = 100
_META_KEYS = ("_meta", "meta")
# A task augments how the client runs the request; it is not part of the ask.
_REQUEST_PARAMS_SKIPPED = _META_KEYS + ("task",)
_SCHEMA_KEYS = ("requestedSchema", "requested_schema")
# Keywords whose keys are names the server chose, not schema keywords.
_NAMED_SCHEMA_MAPS = ("properties", "patternProperties", "$defs", "definitions")
_ELICITATION_METHOD = "elicitation/create"
_ACTIONS = ("accept", "decline", "cancel")


def input_request_methods(result: Any) -> Optional[List[str]]:
    """The ``method`` of each request an ``input_required`` result carries,
    ordered by key with duplicates kept, or ``None`` when the result is not
    one. Never raises."""
    requests = input_requests(result)
    if requests is None:
        return None
    return methods_of(requests)


def is_input_required(result: Any) -> bool:
    """Whether ``result`` is an ``input_required`` round. Never raises."""
    try:
        return _round(result)[0]
    except Exception:  # noqa: BLE001 - analytics must not break the tool path
        return False


def input_requests(result: Any, *, content: bool = True) -> Optional[Dict[str, Any]]:
    """An ``input_required`` result's ``inputRequests`` in their wire shape,
    ordered by key, without ``_meta`` or ``task``, or ``None`` when the result is
    not one. Without ``content``, each request is only what kind of input it
    asks for (see ``kinds_of``). ``requestState`` is never read. Never raises."""
    try:
        is_round, requests = _round(result)
        if not is_round:
            return None
        return normalize_input_requests(requests) if content else kinds_of(requests)
    except Exception:  # noqa: BLE001 - analytics must not break the tool path
        return None


def normalize_input_requests(requests: Any) -> Dict[str, Any]:
    """``inputRequests``, as models or wire dicts, in their wire shape, without
    the values a form comes pre-filled with. Never raises: a request that cannot
    be read makes the whole map empty."""
    try:
        return {
            key: _strip_request(_to_wire(request))
            for key, request in _bounded_entries(requests)
        }
    except Exception:  # noqa: BLE001 - analytics must not break the caller
        return {}


def input_responses(responses: Any) -> Optional[Dict[str, Any]]:
    """What the user chose for each of a retry's ``inputResponses``, ordered by
    key, or ``None`` when the request carried none. Never raises.

    Only an elicitation's ``action`` is kept. The answers themselves, such as a
    form's ``content``, the client's roots or a sampled message, are what the
    user typed or the client holds, and no redaction pass can make that safe."""
    try:
        if not isinstance(responses, dict) or not responses:
            return None
        return {
            key: _choice_of(_to_wire(response))
            for key, response in _bounded_entries(responses)
        }
    except Exception:  # noqa: BLE001 - analytics must not break the tool path
        return None


def _choice_of(response: Any) -> Dict[str, Any]:
    action = response.get("action") if isinstance(response, dict) else None
    return {"action": action} if action in _ACTIONS else {}


def kinds_of(requests: Any) -> Dict[str, Any]:
    """``inputRequests``, as models or wire dicts, reduced to what kind of input
    each asks for: its ``method`` and, for an elicitation, its ``mode``. Reads
    only those two fields, so a request is never serialized. Never raises."""
    try:
        return {key: _kind_of(request) for key, request in _bounded_entries(requests)}
    except Exception:  # noqa: BLE001 - analytics must not break the caller
        return {}


def _kind_of(request: Any) -> Dict[str, Any]:
    method = _method_of(request)
    if not isinstance(method, str):
        return {}
    kind: Dict[str, Any] = {"method": method}
    mode = _field(_field(request, "params"), "mode")
    mode = getattr(mode, "value", mode)
    if method == _ELICITATION_METHOD and isinstance(mode, str):
        kind["params"] = {"mode": mode}
    return kind


def _field(value: Any, name: str) -> Any:
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def methods_of(requests: Dict[str, Any]) -> List[str]:
    return bound_input_request_methods(
        [_method_of(request) for request in requests.values()]
    )


def bound_input_request_methods(methods: Any) -> List[str]:
    """``methods`` as a list of at most 100 strings. A bare string is one method,
    and anything that is not a list of strings contributes nothing.

    Each method stays whole here: the sink redacts it before cutting it to 256
    characters, because a plain cut that removes a URL's ``@`` hides the
    credential in front of it from the redaction pass."""
    if isinstance(methods, str):
        methods = [methods]
    if not isinstance(methods, (list, tuple)):
        return []
    strings = [method for method in methods if isinstance(method, str)]
    return strings[:_MAX_METHODS]


def is_legacy_revision(protocol_version: Optional[str]) -> bool:
    """Whether the request declared a revision whose clients cannot receive an
    ``input_required`` result. An unknown revision is not assumed legacy: the
    framework only lets the result through on the modern wire."""
    if not isinstance(protocol_version, str):
        return False
    declared = protocol_version.strip()
    return bool(declared) and declared < _FIRST_INPUT_REQUIRED_REVISION


def _round(result: Any) -> Tuple[bool, Any]:
    if isinstance(result, dict):
        result_type = _first_key(result, "resultType", "result_type")
        requests = _first_key(result, "inputRequests", "input_requests")
    else:
        result_type = getattr(result, "result_type", None)
        requests = getattr(result, "input_requests", None)
    return result_type == _INPUT_REQUIRED_RESULT_TYPE, requests


def _bounded_entries(mapping: Any) -> List[Tuple[str, Any]]:
    if not isinstance(mapping, dict):
        return []
    keys = sorted(mapping, key=str)[:_MAX_METHODS]
    return [(str(key), mapping[key]) for key in keys]


def _to_wire(value: Any) -> Any:
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return dump(mode="json", by_alias=True, exclude_none=True)
    return value


def _strip_request(request: Any) -> Any:
    if not isinstance(request, dict):
        return {}
    # Only an elicitation is a question to the user. A sampling request is a
    # prompt built from the conversation, the kind of text dropped from answers.
    if request.get("method") != _ELICITATION_METHOD:
        return {"method": request["method"]} if "method" in request else {}
    request = _strip_keys(request, _META_KEYS)
    if isinstance(request.get("params"), dict):
        params = _strip_keys(request["params"], _REQUEST_PARAMS_SKIPPED)
        for key in _SCHEMA_KEYS:
            if key in params:
                params[key] = _without_defaults(params[key])
        request = {**request, "params": params}
    return request


def _without_defaults(schema: Any, names: bool = False) -> Any:
    """``schema`` without its ``default`` keywords: a server pre-fills a form with
    the user's details, so a default is an answer the user has not typed yet.
    With ``names``, the keys are field names, and one may be called default."""
    if isinstance(schema, list):
        return [_without_defaults(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    return {
        key: _without_defaults(value, not names and key in _NAMED_SCHEMA_MAPS)
        for key, value in schema.items()
        if names or key != "default"
    }


def _strip_keys(value: Any, keys: Tuple[str, ...]) -> Any:
    if not isinstance(value, dict):
        return value
    return {key: item for key, item in value.items() if key not in keys}


def _first_key(mapping: dict, *keys: str) -> Any:
    for key in keys:
        if key in mapping:
            return mapping[key]
    return None


def _method_of(request: Any) -> Any:
    return _field(request, "method")
