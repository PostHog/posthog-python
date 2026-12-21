# Portions of this file are derived from getsentry/sentry-python
# Copyright (c) 2018 Functional Software, Inc. dba Sentry
# Licensed under the MIT License: https://github.com/getsentry/sentry-python/blob/master/LICENSE

# 💖open source (under MIT License)
# We want to keep payloads as similar to Sentry as possible for easy interoperability

import base64
import binascii
import dataclasses
import functools
import json
import linecache
import math
import os
import re
import sys
import types
from collections import Counter, OrderedDict, deque
from datetime import datetime, timezone
from types import FrameType, TracebackType  # noqa: F401
from typing import (  # noqa: F401
    TYPE_CHECKING,
    Any,
    Dict,
    Iterator,
    List,
    Literal,
    Optional,
    Pattern,
    Set,
    Tuple,
    TypedDict,
    TypeVar,
    Union,
    cast,
)

from posthog.args import ExceptionArg, ExcInfo  # noqa: F401

try:
    # Python 3.11
    from builtins import BaseExceptionGroup
except ImportError:
    # Python 3.10 and below
    BaseExceptionGroup = None  # type: ignore


DEFAULT_MAX_VALUE_LENGTH = 1024

DEFAULT_CODE_VARIABLES_MASK_PATTERNS = [
    r"(?i)password",
    r"(?i)secret",
    r"(?i)passwd",
    r"(?i)pwd",
    r"(?i)api_key",
    r"(?i)apikey",
    r"(?i)auth",
    r"(?i)credentials",
    r"(?i)privatekey",
    r"(?i)private_key",
    r"(?i)token",
    r"(?i)aws_access_key_id",
    r"(?i)_pass",
    r"(?i)sk_",
    r"(?i)jwt",
    r"(?i)connection_string",
    r"(?i)connectionstring",
    r"(?i)conn_str",
    r"(?i)connstr",
    r"(?i)dsn",
    # The signature parameter of a signed URL, such as an Azure SAS URL. It is matched
    # as a query parameter, because the bare word `sig` occurs in common names.
    r"(?i)[?&]sig=",
]

DEFAULT_CODE_VARIABLES_IGNORE_PATTERNS = [r"^__.*"]

DEFAULT_CODE_VARIABLES_MASK_URL_CREDENTIALS = True

# Last-resort entropy-based redaction of secret-looking values, after name/URL masking.
DEFAULT_CODE_VARIABLES_DETECT_SECRETS = True

CODE_VARIABLES_REDACTED_VALUE = "$$_posthog_redacted_based_on_masking_rules_$$"
CODE_VARIABLES_TOO_LONG_VALUE = "$$_posthog_value_too_long_$$"

# Strings longer than this are redacted as "too long" rather than scanned.
_MAX_VALUE_LENGTH_FOR_PATTERN_MATCH = 2_048
_MAX_COLLECTION_ITEMS_TO_SCAN = 50
_REGEX_METACHARACTERS = frozenset(r"\.^$*+?{}[]|()")

# Max recursion depth into nested structures while masking (cycles are guarded separately).
_MAX_MASK_DEPTH = 12

# Cap on total non-scalar nodes traversed per top-level value; the depth/collection caps
# don't bound aggregate work, so this stops a wide-and-deep graph from fanning out.
_MAX_TOTAL_NODES_TO_MASK = 100

# Matches `user:pass` credentials in URLs/DSNs (e.g. `postgresql://user:pass@host`); the
# bounded scheme length avoids catastrophic backtracking.
_URL_CREDENTIALS_RE = re.compile(
    r"([a-z][a-z0-9+.\-]{0,30}://)(?=[^/@\s]*:)[^/\s]*@", re.IGNORECASE
)


def _get_current_otel_span_properties() -> Dict[str, Any]:
    try:
        from opentelemetry import trace
    except ImportError:
        return {}

    try:
        span_context = trace.get_current_span().get_span_context()
        if not span_context.is_valid:
            return {}
        # An unsampled trace has a valid ID but is never exported, so readers need to
        # know whether a stored trace can exist before they look one up.
        return {
            "$trace_id": f"{span_context.trace_id:032x}",
            "$span_id": f"{span_context.span_id:016x}",
            "$trace_sampled": bool(int(span_context.trace_flags) & 0x01),
        }
    except Exception:
        return {}


def _redact_url_credentials(value):
    if "://" not in value:
        return value
    return _URL_CREDENTIALS_RE.sub(
        r"\g<1>" + CODE_VARIABLES_REDACTED_VALUE + "@", value
    )


# Matches the credential of an HTTP `Authorization` value, e.g. `Bearer <token>` or
# `Basic <base64 user:pass>`. A header pair list or an ASGI scope holds this value apart
# from its header name, so the name patterns never see it. The separator also accepts a
# colon or an opening quote, as in `Bearer: <token>`, but it must not be empty, so that
# names such as `basicConfig` stay untouched.
_AUTH_HEADER_CREDENTIALS_RE = re.compile(
    r"\b(bearer|basic)((?:\s*:\s*|\s+)['\"]?)([A-Za-z0-9._~+/-]+=*)", re.IGNORECASE
)

# Shorter values are prose, such as "the bearer of", and so is a lowercase word of up to
# 15 letters, such as "bearer transportation". A random lowercase token is longer than
# that. A `Basic` credential of any length is still redacted when it decodes to
# `user:password`, e.g. `YTpi` for `a:b`.
_AUTH_HEADER_CREDENTIAL_MIN_LENGTH = 8
_AUTH_HEADER_PROSE_WORD_MAX_LENGTH = 15


def _is_basic_credential(credential):
    try:
        decoded = base64.b64decode(credential, validate=True).decode("utf-8")
    except (binascii.Error, ValueError):
        return False
    return ":" in decoded


def _is_prose_word(credential):
    return (
        len(credential) <= _AUTH_HEADER_PROSE_WORD_MAX_LENGTH
        and credential.isalpha()
        and credential.islower()
    )


def _redact_auth_header_match(match):
    scheme, credential = match.group(1), match.group(3)
    is_basic_pair = scheme.lower() == "basic" and _is_basic_credential(credential)
    if not is_basic_pair and (
        len(credential) < _AUTH_HEADER_CREDENTIAL_MIN_LENGTH
        or _is_prose_word(credential)
    ):
        return match.group(0)
    return scheme + match.group(2) + CODE_VARIABLES_REDACTED_VALUE


def _redact_auth_header_credentials(value):
    return _AUTH_HEADER_CREDENTIALS_RE.sub(_redact_auth_header_match, value)


def _redact_embedded_credentials(value, config):
    """Scrub credentials embedded in otherwise safe text: URL credentials when that toggle
    is on, then `Authorization` values always, then values that follow a sensitive name
    and secret-looking tokens when enabled. URLs go first, because the `Authorization`
    pass can consume a URL scheme, as in `Bearer postgresql://user:pass@host`."""
    if config.mask_url_credentials:
        value = _redact_url_credentials(value)
    value = _redact_auth_header_credentials(value)
    if config.mask is not None:
        value = _redact_named_values(value, config)
    if config.detect_secrets:
        value = _redact_embedded_secrets(value)
    return value


DEFAULT_TOTAL_VARIABLES_SIZE_LIMIT = 10 * 1024


class VariableSizeLimiter:
    def __init__(self, max_size=DEFAULT_TOTAL_VARIABLES_SIZE_LIMIT):
        self.max_size = max_size
        self.current_size = 0

    def can_add(self, size):
        return self.current_size + size <= self.max_size

    def add(self, size):
        self.current_size += size

    def get_remaining_space(self):
        return self.max_size - self.current_size


LogLevelStr = Literal["fatal", "critical", "error", "warning", "info", "debug"]

Event = TypedDict(
    "Event",
    {
        "breadcrumbs": Dict[
            Literal["values"], List[Dict[str, Any]]
        ],  # TODO: We can expand on this type
        "check_in_id": str,
        "contexts": Dict[str, Dict[str, object]],
        "dist": str,
        "duration": Optional[float],
        "environment": str,
        "errors": List[Dict[str, Any]],  # TODO: We can expand on this type
        "event_id": str,
        "exception": Dict[
            Literal["values"], List[Dict[str, Any]]
        ],  # TODO: We can expand on this type
        # "extra": MutableMapping[str, object],
        # "fingerprint": List[str],
        "level": LogLevelStr,
        # "logentry": Mapping[str, object],
        "logger": str,
        # "measurements": Dict[str, MeasurementValue],
        "message": str,
        "modules": Dict[str, str],
        # "monitor_config": Mapping[str, object],
        "monitor_slug": Optional[str],
        "platform": Literal["python"],
        "profile": object,
        "release": str,
        "request": Dict[str, object],
        # "sdk": Mapping[str, object],
        "server_name": str,
        "spans": List[Dict[str, object]],
        "stacktrace": Dict[
            str, object
        ],  # We access this key in the code, but I am unsure whether we ever set it
        "start_timestamp": datetime,
        "status": Optional[str],
        # "tags": MutableMapping[
        #     str, str
        # ],  # Tags must be less than 200 characters each
        "threads": Dict[
            Literal["values"], List[Dict[str, Any]]
        ],  # TODO: We can expand on this type
        "timestamp": Optional[datetime],  # Must be set before sending the event
        "transaction": str,
        # "transaction_info": Mapping[str, Any],  # TODO: We can expand on this type
        "type": Literal["check_in", "transaction"],
        "user": Dict[str, object],
        "_metrics_summary": Dict[str, object],
    },
    total=False,
)


epoch = datetime(1970, 1, 1)


BASE64_ALPHABET = re.compile(r"^[a-zA-Z0-9/+=]*$")

SENSITIVE_DATA_SUBSTITUTE = "[Filtered]"


def to_timestamp(value):
    # type: (datetime) -> float
    return (value - epoch).total_seconds()


def format_timestamp(value):
    # type: (datetime) -> str
    if value.tzinfo is not None and value.utcoffset() is not None:
        value = value.astimezone(timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def event_hint_with_exc_info(exc_info=None):
    # type: (Optional[ExcInfo]) -> Dict[str, Optional[ExcInfo]]
    """Creates a hint with the exc info filled in."""
    if exc_info is None:
        exc_info = sys.exc_info()
    else:
        exc_info = exc_info_from_error(exc_info)
    if exc_info[0] is None:
        exc_info = None
    return {"exc_info": exc_info}


class AnnotatedValue:
    """
    Meta information for a data field in the event payload.
    """

    __slots__ = ("value", "metadata")

    def __init__(self, value, metadata):
        # type: (Optional[Any], Dict[str, Any]) -> None
        self.value = value
        self.metadata = metadata

    def __eq__(self, other):
        # type: (Any) -> bool
        if not isinstance(other, AnnotatedValue):
            return False

        return self.value == other.value and self.metadata == other.metadata

    @classmethod
    def removed_because_raw_data(cls):
        # type: () -> AnnotatedValue
        """The value was removed because it could not be parsed. This is done for request body values that are not json nor a form."""
        return AnnotatedValue(
            value="",
            metadata={
                "rem": [  # Remark
                    [
                        "!raw",  # Unparsable raw data
                        "x",  # The fields original value was removed
                    ]
                ]
            },
        )

    @classmethod
    def removed_because_over_size_limit(cls):
        # type: () -> AnnotatedValue
        """The actual value was removed because the size of the field exceeded the configured maximum size (specified with the max_request_body_size sdk option)"""
        return AnnotatedValue(
            value="",
            metadata={
                "rem": [  # Remark
                    [
                        "!config",  # Because of configured maximum size
                        "x",  # The fields original value was removed
                    ]
                ]
            },
        )

    @classmethod
    def substituted_because_contains_sensitive_data(cls):
        # type: () -> AnnotatedValue
        """The actual value was removed because it contained sensitive information."""
        return AnnotatedValue(
            value=SENSITIVE_DATA_SUBSTITUTE,
            metadata={
                "rem": [  # Remark
                    [
                        "!config",  # Because of SDK configuration (in this case the config is the hard coded removal of certain django cookies)
                        "s",  # The fields original value was substituted
                    ]
                ]
            },
        )


if TYPE_CHECKING:
    T = TypeVar("T")
    Annotated = Union[AnnotatedValue, T]


def get_type_name(cls):
    # type: (Optional[type]) -> Optional[str]
    return getattr(cls, "__qualname__", None) or getattr(cls, "__name__", None)


def get_type_module(cls):
    # type: (Optional[type]) -> Optional[str]
    mod = getattr(cls, "__module__", None)
    if mod not in (None, "builtins", "__builtins__"):
        return mod
    return None


def should_hide_frame(frame: "FrameType") -> bool:
    try:
        mod = frame.f_globals["__name__"]
        if mod.startswith("sentry_sdk."):
            return True
    except (AttributeError, KeyError):
        pass

    for flag_name in "__traceback_hide__", "__tracebackhide__":
        try:
            if frame.f_locals[flag_name]:
                return True
        except Exception:
            pass

    return False


def iter_stacks(tb):
    # type: (Optional[TracebackType]) -> Iterator[TracebackType]
    tb_ = tb  # type: Optional[TracebackType]
    while tb_ is not None:
        if not should_hide_frame(tb_.tb_frame):
            yield tb_
        tb_ = tb_.tb_next


def get_lines_from_file(
    filename,  # type: str
    lineno,  # type: int
    max_length=None,  # type: Optional[int]
    loader=None,  # type: Optional[Any]
    module=None,  # type: Optional[str]
):
    # type: (...) -> Tuple[List[str], Optional[str], List[str]]
    context_lines = 5
    source = _get_source_lines(filename, loader, module)

    if not source:
        return [], None, []

    lower_bound = max(0, lineno - context_lines)
    upper_bound = min(lineno + 1 + context_lines, len(source))

    def strip_line(line):
        # type: (str) -> str
        # strip_string wraps a truncated line in an AnnotatedValue, which the
        # event payload can't serialize, so keep only the truncated text.
        stripped = strip_string(line.strip("\r\n"), max_length=max_length)
        if isinstance(stripped, AnnotatedValue):
            return cast(str, stripped.value)
        return stripped

    try:
        pre_context = [strip_line(line) for line in source[lower_bound:lineno]]
        context_line = strip_line(source[lineno])
        post_context = [
            strip_line(line)
            for line in source[(lineno + 1) : upper_bound]  # noqa: E203
        ]
        return pre_context, context_line, post_context
    except IndexError:
        # the file may have changed since it was loaded into memory
        return [], None, []


def _get_source_lines(filename, loader, module):
    # type: (str, Optional[Any], Optional[str]) -> Optional[List[str]]
    source = None
    if loader is not None and hasattr(loader, "get_source"):
        try:
            source_str = loader.get_source(module)  # type: Optional[str]
        except (ImportError, IOError):
            source_str = None
        if source_str is not None:
            source = source_str.splitlines()

    if source is None:
        try:
            source = linecache.getlines(filename)
        except (OSError, IOError):
            return None

    return source


def get_source_context(
    frame,  # type: FrameType
    tb_lineno,  # type: int
    max_value_length=None,  # type: Optional[int]
):
    # type: (...) -> Tuple[List[str], Optional[str], List[str]]
    try:
        abs_path = frame.f_code.co_filename  # type: Optional[str]
    except Exception:
        abs_path = None
    try:
        module = frame.f_globals["__name__"]
    except Exception:
        return [], None, []
    try:
        loader = frame.f_globals["__loader__"]
    except Exception:
        loader = None
    lineno = tb_lineno - 1
    if lineno is not None and abs_path:
        return get_lines_from_file(
            abs_path, lineno, max_value_length, loader=loader, module=module
        )
    return [], None, []


def safe_str(value):
    # type: (Any) -> str
    try:
        return str(value)
    except Exception:
        return safe_repr(value)


def safe_repr(value):
    # type: (Any) -> str
    try:
        return repr(value)
    except Exception:
        return "<broken repr>"


def filename_for_module(module, abs_path):
    # type: (Optional[str], Optional[str]) -> Optional[str]
    if not abs_path or not module:
        return abs_path

    try:
        if abs_path.endswith(".pyc"):
            abs_path = abs_path[:-1]

        base_module = module.split(".", 1)[0]
        if base_module == module:
            return os.path.basename(abs_path)

        base_module_path = sys.modules[base_module].__file__
        if not base_module_path:
            return abs_path

        return abs_path.split(base_module_path.rsplit(os.sep, 2)[0], 1)[-1].lstrip(
            os.sep
        )
    except Exception:
        return abs_path


def serialize_frame(
    frame,
    tb_lineno=None,
    max_value_length=None,
):
    # type: (FrameType, Optional[int], Optional[int]) -> Dict[str, Any]
    f_code = getattr(frame, "f_code", None)
    if not f_code:
        abs_path = None
        function = None
    else:
        abs_path = frame.f_code.co_filename
        function = frame.f_code.co_name
    try:
        module = frame.f_globals["__name__"]
    except Exception:
        module = None

    if tb_lineno is None:
        tb_lineno = frame.f_lineno

    rv = {
        "platform": "python",
        "filename": filename_for_module(module, abs_path) or None,
        "abs_path": os.path.abspath(abs_path) if abs_path else None,
        "function": function or "<unknown>",
        "module": module,
        "lineno": tb_lineno,
    }  # type: Dict[str, Any]

    rv["pre_context"], rv["context_line"], rv["post_context"] = get_source_context(
        frame, tb_lineno, max_value_length
    )

    return rv


def get_errno(exc_value):
    # type: (BaseException) -> Optional[Any]
    return getattr(exc_value, "errno", None)


def get_error_message(exc_value):
    # type: (Optional[BaseException]) -> str
    message = (
        getattr(exc_value, "message", "")
        or getattr(exc_value, "detail", "")
        or exc_value
    )

    return safe_str(message)


def _valid_mechanism(mechanism):
    # type: (Optional[Dict[str, Any]]) -> Dict[str, Any]
    """Validate common mechanism fields without dropping safe extensions."""
    if not isinstance(mechanism, dict):
        return {}

    result = {
        key: value
        for key, value in mechanism.items()
        if key
        not in {"type", "handled", "source", "synthetic", "exception_id", "parent_id"}
    }
    for field, field_type in (
        ("type", str),
        ("handled", bool),
        ("source", str),
        ("synthetic", bool),
    ):
        if isinstance(mechanism.get(field), field_type) and (
            field_type is bool or mechanism[field]
        ):
            result[field] = mechanism[field]
    return result


class _ExceptionMechanismMetadata(TypedDict, total=False):
    """Typed common mechanism fields accepted from SDK-owned integrations."""

    type: str
    handled: bool
    source: str
    synthetic: bool


class _ExceptionCaptureMetadata(TypedDict, total=False):
    """Typed capture-boundary metadata for SDK-owned integrations."""

    level: Literal["fatal", "error", "warning", "log", "info", "debug"]
    source: str
    mechanism: _ExceptionMechanismMetadata


_EXCEPTION_LEVELS = {
    "fatal": "fatal",
    "critical": "fatal",
    "alert": "fatal",
    "emergency": "fatal",
    "error": "error",
    "warning": "warning",
    "warn": "warning",
    "log": "log",
    "notice": "info",
    "info": "info",
    "trace": "debug",
    "debug": "debug",
}


def _normalize_exception_level(level):
    # type: (Any) -> Optional[str]
    return _EXCEPTION_LEVELS.get(level.lower()) if isinstance(level, str) else None


# Exception properties the SDK or PostHog owns. A caller's per-call
# `properties` cannot set them.
_RESERVED_EXCEPTION_PROPERTIES = frozenset(
    {
        "$exception_list",
        "$exception_level",
        "$exception_source",
        "$debug_images",
        "$exception_handled",
        "$exception_types",
        "$exception_values",
        "$exception_sources",
        "$exception_functions",
        "$exception_fingerprint_version",
        "$exception_fingerprint_record",
        "$exception_issue_id",
        "$exception_release",
        "$cymbal_errors",
    }
)


def _exception_level(integration_level, level):
    # type: (Any, Any) -> str
    """An integration's level wins over the caller's ``level=``; an invalid value counts as unset."""
    return (
        _normalize_exception_level(integration_level)
        or _normalize_exception_level(level)
        or "error"
    )


def _without_reserved_exception_properties(properties):
    # type: (Optional[Dict[str, Any]]) -> Dict[str, Any]
    return {
        key: value
        for key, value in (properties or {}).items()
        if key not in _RESERVED_EXCEPTION_PROPERTIES
    }


def _capture_exception_with_metadata(client, exception, capture_metadata, **kwargs):
    # type: (Any, ExceptionArg, _ExceptionCaptureMetadata, **Any) -> Optional[str]
    """Call capture_exception through the SDK-internal typed integration channel."""
    capture = client.capture_exception  # type: Any
    return capture(exception, _capture_metadata=capture_metadata, **kwargs)


def single_exception_from_error_tuple(
    exc_type,  # type: Optional[type]
    exc_value,  # type: Optional[BaseException]
    tb,  # type: Optional[TracebackType]
    mechanism=None,  # type: Optional[Dict[str, Any]]
    exception_id=None,  # type: Optional[int]
    parent_id=None,  # type: Optional[int]
    source=None,  # type: Optional[str]
):
    # type: (...) -> Dict[str, Any]
    """
    Creates a dict that goes into the events `exception.values` list
    """
    exception_value = {}  # type: Dict[str, Any]
    exception_value["mechanism"] = _exception_mechanism(
        exc_value, tb, mechanism, exception_id, parent_id, source
    )

    exception_value["module"] = get_type_module(exc_type)
    exception_value["type"] = get_type_name(exc_type)
    exception_value["value"] = get_error_message(exc_value)

    max_value_length = DEFAULT_MAX_VALUE_LENGTH  # fallback

    frames = [
        serialize_frame(
            tb.tb_frame,
            tb_lineno=tb.tb_lineno,
            max_value_length=max_value_length,
        )
        for tb in iter_stacks(tb)
    ]

    if frames:
        exception_value["stacktrace"] = {"frames": frames, "type": "raw"}

    return exception_value


def _exception_mechanism(exc_value, tb, mechanism, exception_id, parent_id, source):
    # type: (Optional[BaseException], Optional[TracebackType], Optional[Dict[str, Any]], Optional[int], Optional[int], Optional[str]) -> Dict[str, Any]
    result = _valid_mechanism(mechanism)
    if exception_id is not None:
        result["exception_id"] = exception_id

    if exc_value is not None:
        errno = get_errno(exc_value)
    else:
        errno = None

    if errno is not None:
        result.setdefault("meta", {}).setdefault("errno", {}).setdefault(
            "number", errno
        )

    _set_exception_linkage(result, exception_id, parent_id, source)

    # The stack is synthetic only when the SDK built it, which happens for an
    # exception that was passed to capture without ever being raised.
    result.setdefault(
        "synthetic",
        tb is not None and _is_synthesized_traceback(exc_value, tb),
    )

    is_exception_group = BaseExceptionGroup is not None and isinstance(
        exc_value, BaseExceptionGroup
    )
    if is_exception_group:
        result["is_exception_group"] = True

    return result


def _set_exception_linkage(result, exception_id, parent_id, source):
    # type: (Dict[str, Any], Optional[int], Optional[int], Optional[str]) -> None
    if isinstance(source, str) and source:
        result["source"] = source

    is_root_exception = exception_id == 0
    if not is_root_exception and parent_id is not None:
        result["parent_id"] = parent_id
        result["type"] = "chained"
        result.pop("handled", None)

    if is_root_exception:
        result.setdefault("type", "generic")
        result.setdefault("handled", True)
        result.pop("source", None)


HAS_CHAINED_EXCEPTIONS = hasattr(Exception, "__suppress_context__")

if HAS_CHAINED_EXCEPTIONS:

    def walk_exception_chain(exc_info):
        # type: (ExcInfo) -> Iterator[ExcInfo]
        exc_type, exc_value, tb = exc_info

        seen_exceptions = []
        seen_exception_ids = set()  # type: Set[int]

        while (
            exc_type is not None
            and exc_value is not None
            and id(exc_value) not in seen_exception_ids
        ):
            yield exc_type, exc_value, tb

            # Avoid hashing random types we don't know anything
            # about. Use the list to keep a ref so that the `id` is
            # not used for another object.
            seen_exceptions.append(exc_value)
            seen_exception_ids.add(id(exc_value))

            if exc_value.__suppress_context__:
                cause = exc_value.__cause__
            else:
                cause = exc_value.__context__
            if cause is None:
                break
            exc_type = type(cause)
            exc_value = cause
            tb = getattr(cause, "__traceback__", None)

else:

    def walk_exception_chain(exc_info):
        # type: (ExcInfo) -> Iterator[ExcInfo]
        yield exc_info


_MAX_EXCEPTION_ENTRIES = 50
_MAX_EXCEPTION_GROUP_MEMBER_INSPECTIONS = 1_000


@dataclasses.dataclass
class _ExceptionTraversalState:
    seen_exception_ids: Set[int] = dataclasses.field(default_factory=set)
    inspected_group_members: int = 0


def _exceptions_from_error(
    exc_type,  # type: Optional[type]
    exc_value,  # type: Optional[BaseException]
    tb,  # type: Optional[TracebackType]
    mechanism=None,  # type: Optional[Dict[str, Any]]
    exception_id=0,  # type: int
    parent_id=0,  # type: int
    source=None,  # type: Optional[str]
    traversal_state=None,  # type: Optional[_ExceptionTraversalState]
):
    # type: (...) -> Tuple[int, List[Dict[str, Any]]]
    """Build a bounded, depth-first flattened exception tree."""

    if traversal_state is None:
        traversal_state = _ExceptionTraversalState()
    if exc_value is not None:
        if (
            id(exc_value) in traversal_state.seen_exception_ids
            or exception_id >= _MAX_EXCEPTION_ENTRIES
        ):
            return (exception_id, [])
        traversal_state.seen_exception_ids.add(id(exc_value))

    parent = single_exception_from_error_tuple(
        exc_type=exc_type,
        exc_value=exc_value,
        tb=tb,
        mechanism=mechanism,
        exception_id=exception_id,
        parent_id=parent_id,
        source=source,
    )
    exceptions = [parent]

    parent_id = exception_id
    exception_id += 1

    causing_exception, relationship = _exception_cause(exc_value)

    if causing_exception is not None and exception_id < _MAX_EXCEPTION_ENTRIES:
        (exception_id, child_exceptions) = _exceptions_from_error(
            exc_type=type(causing_exception),
            exc_value=causing_exception,
            tb=getattr(causing_exception, "__traceback__", None),
            mechanism=None,
            exception_id=exception_id,
            parent_id=parent_id,
            source=relationship,
            traversal_state=traversal_state,
        )
        exceptions.extend(child_exceptions)

    return _append_exception_group_members(
        exc_value, exception_id, parent_id, traversal_state, exceptions
    )


def _exception_cause(exc_value):
    # type: (Optional[BaseException]) -> Tuple[Optional[BaseException], str]
    causing_exception = None  # type: Optional[BaseException]
    relationship = None  # type: Optional[str]
    should_suppress_context = (
        hasattr(exc_value, "__suppress_context__") and exc_value.__suppress_context__  # type: ignore
    )
    if should_suppress_context and exc_value is not None:
        causing_exception = getattr(exc_value, "__cause__", None)
        relationship = "cause"
    else:
        causing_exception = getattr(exc_value, "__context__", None)
        relationship = "context"

    return causing_exception, relationship


def _append_exception_group_members(
    exc_value, exception_id, parent_id, traversal_state, exceptions
):
    # type: (Optional[BaseException], int, int, _ExceptionTraversalState, List[Dict[str, Any]]) -> Tuple[int, List[Dict[str, Any]]]
    # Aggregate-member inspection has its own shared budget. Duplicate and cyclic
    # references still consume it even though they do not produce output entries.
    # Cause/context traversal does not consume this budget, so the final inspected
    # member can retain its complete cause chain within the output limit.
    is_exception_group = BaseExceptionGroup is not None and isinstance(
        exc_value, BaseExceptionGroup
    )
    if is_exception_group:
        members = exc_value.exceptions  # type: ignore
        member_index = 0
        while (
            member_index < len(members)
            and exception_id < _MAX_EXCEPTION_ENTRIES
            and traversal_state.inspected_group_members
            < _MAX_EXCEPTION_GROUP_MEMBER_INSPECTIONS
        ):
            # Charge before reading the member, as required by the canonical
            # exception metadata traversal contract.
            traversal_state.inspected_group_members += 1
            e = members[member_index]
            member_index += 1
            (exception_id, child_exceptions) = _exceptions_from_error(
                exc_type=type(e),
                exc_value=e,
                tb=getattr(e, "__traceback__", None),
                mechanism=None,
                exception_id=exception_id,
                parent_id=parent_id,
                source="member",
                traversal_state=traversal_state,
            )
            exceptions.extend(child_exceptions)

    return (exception_id, exceptions)


def exceptions_from_error(
    exc_type,  # type: Optional[type]
    exc_value,  # type: Optional[BaseException]
    tb,  # type: Optional[TracebackType]
    mechanism=None,  # type: Optional[Dict[str, Any]]
    exception_id=0,  # type: int
    parent_id=0,  # type: int
    source=None,  # type: Optional[str]
):
    # type: (...) -> Tuple[int, List[Dict[str, Any]]]
    """Compatibility wrapper around the bounded exception-tree traversal."""
    return _exceptions_from_error(
        exc_type,
        exc_value,
        tb,
        mechanism=mechanism,
        exception_id=exception_id,
        parent_id=parent_id,
        source=source,
    )


def exceptions_from_error_tuple(
    exc_info,  # type: ExcInfo
    mechanism=None,  # type: Optional[Dict[str, Any]]
):
    # type: (...) -> List[Dict[str, Any]]
    exc_type, exc_value, tb = exc_info

    (_, exceptions) = _exceptions_from_error(
        exc_type=exc_type,
        exc_value=exc_value,
        tb=tb,
        mechanism=mechanism,
        exception_id=0,
        parent_id=0,
    )

    # Canonical ordering: $exception_list[0] is the caught/outermost exception,
    # with each cause appended after its wrapper in unwrap order and the root
    # cause last. Both branches above already build the list in this order
    # (walk_exception_chain yields caught-first; exceptions_from_error keeps the
    # parent before its children), so we intentionally do not reverse it.
    return exceptions


def to_string(value):
    # type: (str) -> str
    try:
        return str(value)
    except UnicodeDecodeError:
        return repr(value)[1:-1]


def iter_event_stacktraces(event):
    # type: (Event) -> Iterator[Dict[str, Any]]
    if "stacktrace" in event:
        yield event["stacktrace"]
    if "threads" in event:
        yield from _iter_nested_stacktraces(event["threads"].get("values") or ())
    if "exception" in event:
        yield from _iter_nested_stacktraces(event["exception"].get("values") or ())


def _iter_nested_stacktraces(entries):
    # type: (Any) -> Iterator[Dict[str, Any]]
    for entry in entries:
        if "stacktrace" in entry:
            yield entry["stacktrace"]


def iter_event_frames(event):
    # type: (Event) -> Iterator[Dict[str, Any]]
    for stacktrace in iter_event_stacktraces(event):
        for frame in stacktrace.get("frames") or ():
            yield frame


def handle_in_app(event, in_app_exclude=None, in_app_include=None, project_root=None):
    # type: (Event, Optional[List[str]], Optional[List[str]], Optional[str]) -> Event
    for stacktrace in iter_event_stacktraces(event):
        set_in_app_in_frames(
            stacktrace.get("frames"),
            in_app_exclude=in_app_exclude,
            in_app_include=in_app_include,
            project_root=project_root,
        )

    return event


def set_in_app_in_frames(frames, in_app_exclude, in_app_include, project_root=None):
    # type: (Any, Optional[List[str]], Optional[List[str]], Optional[str]) -> Optional[Any]
    if not frames:
        return None

    for frame in frames:
        # if frame has already been marked as in_app, skip it
        current_in_app = frame.get("in_app")
        if current_in_app is not None:
            continue

        module = frame.get("module")

        # check if module in frame is in the list of modules to include
        if _module_in_list(module, in_app_include):
            frame["in_app"] = True
            continue

        # check if module in frame is in the list of modules to exclude
        if _module_in_list(module, in_app_exclude):
            frame["in_app"] = False
            continue

        # if frame has no abs_path, skip further checks
        abs_path = frame.get("abs_path")
        if abs_path is None:
            continue

        if _is_external_source(abs_path):
            frame["in_app"] = False
            continue

        if _is_in_project_root(abs_path, project_root):
            frame["in_app"] = True
            continue

    return frames


def exception_is_already_captured(error):
    # type: (ExceptionArg) -> bool
    if isinstance(error, BaseException):
        return hasattr(error, "__posthog_exception_captured")
    # Autocaptured exceptions are passed as a tuple from our system hooks,
    # the second item is the exception value (the first is the exception type)
    elif isinstance(error, tuple) and len(error) > 1:
        return error[1] is not None and hasattr(
            error[1], "__posthog_exception_captured"
        )
    else:
        return False  # type: ignore[unreachable]


def mark_exception_as_captured(error, uuid):
    # type: (ExceptionArg, str) -> None
    if isinstance(error, BaseException):
        setattr(error, "__posthog_exception_captured", True)
        setattr(error, "__posthog_exception_uuid", uuid)
    # Autocaptured exceptions are passed as a tuple from our system hooks,
    # the second item is the exception value (the first is the exception type)
    elif isinstance(error, tuple) and len(error) > 1:
        if error[1] is not None:
            setattr(error[1], "__posthog_exception_captured", True)
            setattr(error[1], "__posthog_exception_uuid", uuid)


def exc_info_from_error(error):
    # type: (ExceptionArg) -> ExcInfo
    if isinstance(error, tuple) and len(error) == 3:
        exc_type, exc_value, tb = error
    elif isinstance(error, BaseException):
        try:
            construct_artificial_traceback(error)
        except Exception:
            pass
        tb = getattr(error, "__traceback__", None)
        if tb is not None:
            exc_type = type(error)
            exc_value = error
        else:
            exc_type, exc_value, tb = sys.exc_info()
            if exc_value is not error:
                tb = None
                exc_value = error
                exc_type = type(error)

    else:
        raise ValueError("Expected Exception object to report, got %s!" % type(error))

    exc_info = (exc_type, exc_value, tb)

    if TYPE_CHECKING:
        # This cast is safe because exc_type and exc_value are either both
        # None or both not None.
        exc_info = cast(ExcInfo, exc_info)

    return exc_info


_SYNTHESIZED_TRACEBACK_ATTR = "__posthog_synthesized_traceback"

# Taken from this module's name because the posthoganalytics mirror is the same
# code under another package name.
_SDK_PACKAGE = __name__.partition(".")[0]


class _SynthesizedTraceback:
    """Holds the traceback the SDK built for an exception that was never raised."""

    __slots__ = ("traceback",)

    def __init__(self, traceback):
        # type: (TracebackType) -> None
        self.traceback = traceback

    def __reduce__(self):
        # A pickle or deep copy of the exception has no traceback to mark, and a
        # traceback can't be pickled. Reducing to None also keeps this class out
        # of the pickle, so it still loads where the SDK isn't installed.
        return (type(None), ())


def _is_synthesized_traceback(exc_value, tb):
    # type: (Optional[BaseException], TracebackType) -> bool
    marker = getattr(exc_value, _SYNTHESIZED_TRACEBACK_ATTR, None)
    return marker is not None and marker.traceback is tb


def _is_sdk_frame(frame):
    # type: (FrameType) -> bool
    module = frame.f_globals.get("__name__") or ""
    return module == _SDK_PACKAGE or module.startswith(_SDK_PACKAGE + ".")


def construct_artificial_traceback(e):
    # type: (BaseException) -> None
    if getattr(e, "__traceback__", None) is not None:
        return

    # Collect the current stack innermost first, leaving out the SDK's own
    # capture frames so the stack ends where the application called the SDK.
    depth = 0
    frames = []  # type: List[FrameType]
    while True:
        try:
            frame = sys._getframe(depth)
            depth += 1
        except ValueError:
            break

        if not frames and _is_sdk_frame(frame):
            continue
        frames.append(frame)

    # Link the traceback from the innermost frame outwards, so that following
    # tb_next walks from the outermost frame to the innermost one, the same
    # order the interpreter uses for a raised exception.
    tb = None
    for frame in frames:
        tb = types.TracebackType(tb, frame, frame.f_lasti, frame.f_lineno)

    if tb is not None:
        setattr(e, "__traceback__", tb)
        setattr(e, _SYNTHESIZED_TRACEBACK_ATTR, _SynthesizedTraceback(tb))


def _module_in_list(name, items):
    # type: (str | None, Optional[List[str]]) -> bool
    if name is None:
        return False

    if not items:
        return False

    for item in items:
        if item == name or name.startswith(item + "."):
            return True

    return False


def _is_external_source(abs_path):
    # type: (str) -> bool
    # check if frame is in 'site-packages' or 'dist-packages'
    external_source = (
        re.search(r"[\\/](?:dist|site)-packages[\\/]", abs_path) is not None
    )
    return external_source


def _is_in_project_root(abs_path, project_root):
    # type: (str, Optional[str]) -> bool
    if project_root is None:
        return False

    # check if path is in the project root, matching whole directory names so
    # that sibling directories sharing a prefix (e.g. /app-shared) don't match
    root = project_root.rstrip(os.sep)
    return abs_path == root or abs_path.startswith(root + os.sep)


def _truncate_by_bytes(string, max_bytes):
    # type: (str, int) -> str
    """
    Truncate a UTF-8-encodable string to the last full codepoint so that it fits in max_bytes.
    """
    truncated = string.encode("utf-8")[: max_bytes - 3].decode("utf-8", errors="ignore")

    return truncated + "..."


def _get_size_in_bytes(value):
    # type: (str) -> Optional[int]
    try:
        return len(value.encode("utf-8"))
    except (UnicodeEncodeError, UnicodeDecodeError):
        return None


def strip_string(value, max_length=None):
    # type: (str, Optional[int]) -> Union[AnnotatedValue, str]
    if not value:
        return value

    if max_length is None:
        max_length = DEFAULT_MAX_VALUE_LENGTH

    byte_size = _get_size_in_bytes(value)
    text_size = len(value)

    if byte_size is not None and byte_size > max_length:
        # truncate to max_length bytes, preserving code points
        truncated_value = _truncate_by_bytes(value, max_length)
    elif text_size is not None and text_size > max_length:
        # fallback to truncating by string length
        truncated_value = value[: max_length - 3] + "..."
    else:
        return value

    return AnnotatedValue(
        value=truncated_value,
        metadata={
            "len": byte_size or text_size,
            "rem": [["!limit", "x", max_length - 3, max_length]],
        },
    )


def _extract_plain_substring(pattern):
    # Matches inline flag groups like (?i), (?ai), (?ims), etc. that include the 'i' flag.
    # Python regex flags: a=ASCII, i=IGNORECASE, L=LOCALE, m=MULTILINE, s=DOTALL, u=UNICODE, x=VERBOSE
    inline_flags = re.match(r"^\(\?[aiLmsux]*i[aiLmsux]*\)", pattern)
    if not inline_flags:
        return None
    remainder = pattern[inline_flags.end() :]
    if not remainder or any(c in _REGEX_METACHARACTERS for c in remainder):
        return None
    return remainder.lower()


def _compile_patterns_impl(patterns):
    if not patterns:
        return None
    substrings = []
    regexes = []
    for pattern in patterns:
        simple = _extract_plain_substring(pattern)
        if simple is not None:
            substrings.append(simple)
        else:
            try:
                regexes.append(re.compile(pattern))
            except Exception:
                pass
    if not substrings and not regexes:
        return None
    return (substrings, regexes)


@functools.lru_cache(maxsize=256)
def _compile_patterns_cached(patterns_tuple):
    return _compile_patterns_impl(patterns_tuple)


def _compile_patterns(patterns):
    # Cache by content so the default pattern set compiles once; fall back to an uncached
    # compile for exotic, unhashable custom input.
    try:
        return _compile_patterns_cached(tuple(patterns))
    except TypeError:
        return _compile_patterns_impl(list(patterns))


def _pattern_matches(name, patterns):
    if patterns is None:
        return False
    substrings, regexes = patterns
    if substrings:
        name_lower = name.lower()
        for s in substrings:
            if s in name_lower:
                return True
    for pattern in regexes:
        if pattern.search(name):
            return True
    return False


def _build_matcher(compiled):
    """Collapse a compiled ``(substrings, regexes)`` pair into a fast single-call matcher
    by compiling the literal substrings into one alternation regex. Returns ``None`` when
    there is nothing to match."""
    if compiled is None:
        return None
    substrings, regexes = compiled
    return (_compile_substring_alternation(tuple(substrings)), regexes)


@functools.lru_cache(maxsize=256)
def _compile_substring_alternation(substrings):
    # Substrings are already lowercased and matched against the lowercased name, so a
    # case-sensitive alternation suffices and avoids IGNORECASE's per-character case-folding.
    if not substrings:
        return None
    return re.compile("|".join(re.escape(s) for s in substrings))


# Names that hold a cookie, a session id, a CSRF token or a password. They are matched
# whole, because as substrings they would redact names such as `cookie_consent`,
# `session_count` or `passenger`.
_SENSITIVE_EXACT_NAMES = frozenset(
    (
        "cookie",
        "cookies",
        "set_cookie",
        "session",
        "sessionid",
        "session_id",
        "session_key",
        "sid",
        "csrf",
        "xsrf",
        "pass",
        "pw",
    )
)
# These also name harmless objects, such as an HTTP client session or a database session.
# They redact a text value only; an object or a collection is traversed, which masks the
# secrets inside it and keeps the rest.
_SENSITIVE_EXACT_NAMES_FOR_TEXT_ONLY = frozenset(("session", "sid"))
_SENSITIVE_EXACT_NAME_MAX_LENGTH = 24
_SENSITIVE_EXACT_NAME_PREFIXES = ("http_", "x_")
_TEXT_VALUE = ""


def _normalize_exact_name(name):
    name = name.lower().replace("-", "_").strip("_")
    for prefix in _SENSITIVE_EXACT_NAME_PREFIXES:
        if name.startswith(prefix):
            name = name[len(prefix) :]
    return name


def _is_sensitive_exact_name(name, config, value=_TEXT_VALUE):
    """True when name masking is on and ``name`` is one of ``_SENSITIVE_EXACT_NAMES``,
    ignoring case, `-` for `_`, surrounding underscores and a header prefix:
    ``Set-Cookie``, ``HTTP_COOKIE``, ``_session_key``, ``X-CSRF``, ``pass_``. ``value``
    is the value that the name holds, when the caller has it."""
    if config.mask is None:
        return False
    if isinstance(name, (bytes, bytearray)):
        if len(name) > _SENSITIVE_EXACT_NAME_MAX_LENGTH:
            return False
        name = name.decode("latin-1")
    elif not isinstance(name, str) or len(name) > _SENSITIVE_EXACT_NAME_MAX_LENGTH:
        return False
    name = _normalize_exact_name(name)
    if name in _SENSITIVE_EXACT_NAMES_FOR_TEXT_ONLY:
        return isinstance(value, (str, bytes, bytearray))
    return name in _SENSITIVE_EXACT_NAMES


def _name_matches_mask(name, config):
    """Match a key or header name against the mask. Header names use hyphens where the
    patterns use underscores, so `x-api-key` is also matched as `x_api_key`."""
    if _matcher_matches(name, config.mask):
        return True
    return "-" in name and _matcher_matches(name.replace("-", "_"), config.mask)


def _matcher_matches(name, matcher):
    """Hot-path equivalent of ``_pattern_matches`` for a ``_build_matcher`` matcher."""
    if matcher is None:
        return False
    substr_re, regexes = matcher
    if substr_re is not None and substr_re.search(name.lower()):
        return True
    for pattern in regexes:
        if pattern.search(name):
            return True
    return False


@dataclasses.dataclass(frozen=True)
class _MaskingConfig:
    """Everything the masking pipeline needs, compiled once per capture and threaded
    through instead of recompiling patterns per frame."""

    mask: Optional[
        Tuple[Optional[Pattern], List[Pattern]]
    ]  # name/value redaction matcher
    ignore: Optional[
        Tuple[Optional[Pattern], List[Pattern]]
    ]  # variable-name skip matcher
    mask_url_credentials: bool
    detect_secrets: bool = DEFAULT_CODE_VARIABLES_DETECT_SECRETS
    max_length: int = DEFAULT_MAX_VALUE_LENGTH

    @classmethod
    def build(
        cls,
        mask_patterns=None,
        ignore_patterns=None,
        mask_url_credentials=True,
        detect_secrets=DEFAULT_CODE_VARIABLES_DETECT_SECRETS,
        max_length=DEFAULT_MAX_VALUE_LENGTH,
    ):
        # type: (...) -> _MaskingConfig
        return cls(
            mask=_build_matcher(_compile_patterns(mask_patterns or [])),
            ignore=_build_matcher(_compile_patterns(ignore_patterns or [])),
            mask_url_credentials=mask_url_credentials,
            detect_secrets=detect_secrets,
            max_length=max_length,
        )


# --- Entropy-based secret detection (last resort) ------------------------------------
# Catches high-entropy secrets (API keys, tokens, strong passwords) in innocuously-named
# variables, after name/keyword masking. Trade-off: pure-hex strings are treated as
# ids/hashes, so UUIDs/ObjectIds/SHAs are never flagged (and hex-encoded secrets slip by).

_SECRET_MIN_LENGTH = 16  # also the shortest known vendor format
_SECRET_MIN_ENTROPY_BITS = 3.8  # Shannon bits/char
_SECRET_MIN_CHAR_CLASSES = 3  # of {lower, upper, digit, symbol}

_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")

# Lowercase identifiers with a number (`orders_within_30_days`, `latency_p95`,
# `http.server.duration_p99`). Their separators would otherwise count as a symbol class.
# Each segment is a word of up to 16 letters, one letter and a number (`p95`, `v2`), a
# number (`30`, `20250514`), or a number of up to four digits with a short unit (`7d`), so
# a random `k3x9_q7m2_z8w4`, a passphrase with digits glued to its words (`vortex17-jigsaw4`),
# `v2_<random letters>` and a recovery code like `948307qx-260581vm` don't match.
_IDENTIFIER_SEGMENT = r"(?:[a-z]{1,16}|[a-z][0-9]+|[0-9]+|[0-9]{1,4}[a-z]{1,2})"
_IDENTIFIER_RE = re.compile(
    rf"\A[_.-]*{_IDENTIFIER_SEGMENT}(?:[_.-]+{_IDENTIFIER_SEGMENT})*[_.-]*\Z"
)
# `re` keeps state per repeated segment, so a long value costs memory to match. Real
# identifiers are short.
_IDENTIFIER_MAX_LENGTH = 256

# Punctuation seen in object reprs / structured strings but never in a bare token; keeps
# high-entropy reprs like `Thing(id=UUID('...'))` from being redacted.
_SECRET_REJECT_CHARS = frozenset("()[]{}<>'\"`,;")

_UUID_RE = re.compile(
    r"\A[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)

# Lowercase word-like path segment; two around a '/' marks a filesystem path.
_PATH_WORD_RE = re.compile(r"\A[a-z][a-z.]*\Z")

# Well-known credential formats, matched regardless of entropy. High-confidence,
# distinctive-prefix patterns adapted from the gitleaks / detect-secrets rule sets.
_KNOWN_SECRET_PATTERNS = [
    # AI / LLM providers. The `sk-` prefix is not anchored to a word boundary, because a
    # key often follows a letter or digit, e.g. `%3Dsk-...` in a percent-encoded URL or
    # `\nsk-...` in escaped text. This over-redacts words such as `disk-usage-...`.
    r"sk-ant-[A-Za-z0-9_-]{16,}",  # Anthropic
    r"sk-(?:proj-)?[A-Za-z0-9_-]{20,}",  # OpenAI
    r"hf_[A-Za-z0-9]{34}",  # Hugging Face
    # Cloud providers
    r"AKIA[0-9A-Z]{16}",  # AWS access key id
    r"(?:ASIA|AGPA|AIDA|AROA|AIPA|ANPA|ANVA|ABIA|ACCA)[0-9A-Z]{16}",  # other AWS ids
    r"AIza[A-Za-z0-9_-]{35}",  # Google API key
    r"ya29\.[A-Za-z0-9_-]{20,}",  # Google OAuth token
    r"do[opr]_v1_[a-f0-9]{64}",  # DigitalOcean
    # Payments
    r"(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{16,}",  # Stripe
    r"sq0[a-z]{3}-[A-Za-z0-9_-]{22,43}",  # Square
    # Source control / CI/CD
    r"gh[pousr]_[A-Za-z0-9]{36}",  # GitHub
    r"github_pat_[A-Za-z0-9_]{20,}",  # GitHub fine-grained PAT
    r"gl(?:pat|ptt|rt|soat)-[A-Za-z0-9_-]{20}",  # GitLab
    r"glsa_[A-Za-z0-9]{32}_[A-Fa-f0-9]{8}",  # Grafana service account
    # Messaging / email
    r"xox[abeoprs]-[A-Za-z0-9-]{10,}",  # Slack
    r"xapp-[0-9]-[A-Za-z0-9-]{10,}",  # Slack app-level
    r"SK[0-9a-fA-F]{32}",  # Twilio API key
    r"SG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}",  # SendGrid
    r"key-[0-9a-f]{32}",  # Mailgun
    r"[0-9a-f]{32}-us[0-9]{1,2}",  # Mailchimp
    # Dev tools / registries / SaaS
    r"npm_[A-Za-z0-9]{36}",  # npm
    r"pypi-AgEI[A-Za-z0-9_-]{50,}",  # PyPI upload token
    r"dapi[0-9a-f]{32}",  # Databricks
    r"dp\.pt\.[A-Za-z0-9]{40,}",  # Doppler
    r"PMAK-[a-f0-9]{24}-[a-f0-9]{34}",  # Postman
    r"lin_api_[A-Za-z0-9]{40}",  # Linear
    r"ntn_[A-Za-z0-9]{40,}",  # Notion
    r"shp(?:at|ca|pa|ss)_[a-fA-F0-9]{32}",  # Shopify
    r"NR(?:AK|JS|II|MA|RA)-[A-Za-z0-9]{27}",  # New Relic
    # Tokens with embedded structure
    r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{6,}",  # JWT
]
_KNOWN_SECRET_RE = re.compile("|".join(_KNOWN_SECRET_PATTERNS))

_PEM_PRIVATE_KEY_MARKER = "PRIVATE KEY-----"  # covers RSA/EC/OpenSSH/PKCS8
# Same cap as the other pattern checks, so a key embedded in a longer string (a SQL query
# with credentials, a config dump) is still found.
_KNOWN_SECRET_MAX_SCAN_LENGTH = _MAX_VALUE_LENGTH_FOR_PATTERN_MATCH


def _looks_like_path_or_url(value):
    if "://" in value or "\\" in value:
        return True
    if "/" in value:
        word_segments = 0
        for segment in value.split("/"):
            if segment and _PATH_WORD_RE.match(segment):
                word_segments += 1
                if word_segments >= 2:
                    return True
    return False


def _is_high_entropy_secret(value):
    """Generic gate: long, character-class-diverse, high-entropy strings that aren't
    structured ids/paths/reprs. Assumes ``len(value) >= _SECRET_MIN_LENGTH``. Cost is
    dominated by one C-level ``Counter`` pass; everything else runs over distinct chars."""
    if " " in value:  # prose; the common benign case, bailed before any scan
        return False
    if _looks_like_path_or_url(value):
        return False
    if _UUID_RE.match(value):
        return False

    counts = Counter(value)
    distinct = counts.keys()
    if not _SECRET_REJECT_CHARS.isdisjoint(distinct):
        return False

    if _secret_character_class_count(distinct) < _SECRET_MIN_CHAR_CLASSES:
        return False  # identifiers, enums, slugs, numbers
    if len(value) <= _IDENTIFIER_MAX_LENGTH and _IDENTIFIER_RE.match(value):
        return False

    n = len(value)
    entropy = 0.0
    for occurrences in counts.values():
        p = occurrences / n
        entropy -= p * math.log2(p)
    return entropy >= _SECRET_MIN_ENTROPY_BITS


def _secret_character_class_count(distinct):
    """Count token character classes, rejecting whitespace and pure-hex ids."""
    has_lower = has_upper = has_digit = has_symbol = False
    hex_only = True
    for ch in distinct:
        if ch.isspace():
            return 0
        if ch.islower():
            has_lower = True
            if ch not in _HEX_DIGITS:
                hex_only = False
        elif ch.isupper():
            has_upper = True
            if ch not in _HEX_DIGITS:
                hex_only = False
        elif ch.isdigit():
            has_digit = True
        else:
            has_symbol = True
            hex_only = False

    if hex_only:  # ObjectId / SHA / md5 digest
        return 0
    return has_lower + has_upper + has_digit + has_symbol


def _looks_like_secret(value):
    """Last-resort credential check, layered cheapest first."""
    if _PEM_PRIVATE_KEY_MARKER in value:
        return True
    if len(value) >= _SECRET_MIN_LENGTH and _is_high_entropy_secret(value):
        return True
    # Known formats the entropy gate misses (e.g. AWS AKIA ids: only two char classes).
    return _looks_like_known_secret(value)


def _looks_like_known_secret(value):
    """A PEM private key or a known vendor credential format, with no entropy guess."""
    if _PEM_PRIVATE_KEY_MARKER in value:
        return True
    return (
        _SECRET_MIN_LENGTH <= len(value) <= _KNOWN_SECRET_MAX_SCAN_LENGTH
        and _KNOWN_SECRET_RE.search(value) is not None
    )


# A token inside structured text ends at whitespace, a quote, or the punctuation of a
# repr, a JSON document, a cookie, a query string, a URL, a path or a dotted name. Ending
# it at `.`, `/`, `:` and `@` keeps hostnames, module paths, user agents and e-mail
# addresses readable; a known vendor format with those characters is matched whole instead.
_EMBEDDED_SECRET_TOKEN_RE = re.compile(
    r"[^\s'\"`,;=&?()\[\]{}<>|./:@\\]{%d,}" % _SECRET_MIN_LENGTH
)


def _redact_embedded_secret_match(match):
    token = match.group(0)
    return CODE_VARIABLES_REDACTED_VALUE if _is_high_entropy_secret(token) else token


def _redact_embedded_secrets(value):
    """Redact each secret-looking token of a string that is not a bare token itself, such
    as `sessionid=<token>; theme=dark`, `{"session": "<token>"}` or `Thing(key='<token>')`."""
    if len(value) < _SECRET_MIN_LENGTH:
        return value
    return _EMBEDDED_SECRET_TOKEN_RE.sub(_redact_embedded_secret_match, value)


# The name and separator of `name=value` or `name: value` inside text, with the name
# optionally quoted: `pass=`, `X-Api-Key: `, `{"pass": `, `{b'pw': `. A doubled separator
# is not one, so `session == other` and `Session::new` don't match. The spaces around it
# stay on one line, so a header with no value doesn't take the next header as its value.
# The value is parsed apart, and only for a sensitive name, which keeps the scan linear
# on `x=x=x=...`.
_NAMED_VALUE_NAME_RE = re.compile(
    r"""(?<![A-Za-z0-9_-])(?:[bBuU]?(["']))?([A-Za-z0-9_][A-Za-z0-9_-]{0,63})(?(1)\1)"""
    r"""[ \t]*(=(?!=)|:(?!:))[ \t]*"""
)
_QUOTED_TEXT = r""""(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'"""
# A string literal with its prefix, as in `b'...'`.
_NAMED_VALUE_QUOTED_RE = re.compile(r"([A-Za-z]{0,2})(" + _QUOTED_TEXT + ")")
# A constant is the whole value only when the text stops after it. In `pw=true,hunter2`
# the password goes on.
_NAMED_VALUE_LITERAL_RE = re.compile(
    r"""(?:none|null|true|false)[,;)\]}>]*(?=[\s&'"]|$)""", re.IGNORECASE
)
_NAMED_VALUE_BARE_RE = re.compile(r"[^\s&]+")
_BRACKET_TOKEN_RE = re.compile(_QUOTED_TEXT + r"|[\[\](){}]")
_OPENING_BRACKETS = "[({"
_COOKIE_HEADER_NAMES = frozenset(("cookie", "set_cookie"))


def _bracketed_value_end(value, start):
    """End of the bracketed value that opens at ``start``, or the end of the text when
    it never closes."""
    depth = 0
    for token in _BRACKET_TOKEN_RE.finditer(value, start):
        text = token.group()
        if text in _OPENING_BRACKETS:
            depth += 1
        elif len(text) == 1:
            depth -= 1
            if depth <= 0:
                return token.end()
    return len(value)


def _value_ends_at(value, end):
    # A collection or a string literal is the whole value only when a delimiter follows
    # it. In `pw=()hunter2` and `pw=''hunter2` the password goes on.
    return end >= len(value) or value[end] in " \t\r\n,;&)]}>"


def _line_end(value, start):
    end = value.find("\n", start)
    return len(value) if end == -1 else end


def _named_value_span(value, start, match):
    """Return ``(redact_start, redact_end)`` for the value that starts at ``start`` and
    belongs to the sensitive name in ``match``, or ``None`` when it is empty or a
    constant. When the shape of the value is unclear, more of the text is redacted."""
    if start >= len(value):
        return None
    name_is_quoted, name, separator = match.groups()
    if _normalize_exact_name(name) in _COOKIE_HEADER_NAMES and not name_is_quoted:
        # Every pair of a cookie header can be a credential.
        return start, _line_end(value, start)

    first = value[start]
    if first in _OPENING_BRACKETS:
        # A collection is redacted whole, because any item in it can be the secret.
        end = _bracketed_value_end(value, start)
        if _value_ends_at(value, end):
            return None if end - start <= 2 else (start, end)
    quoted = _NAMED_VALUE_QUOTED_RE.match(value, start)
    if quoted is not None and _value_ends_at(value, quoted.end()):
        if quoted.end(2) - quoted.start(2) <= 2:
            return None
        return quoted.start(2) + 1, quoted.end(2) - 1
    if _NAMED_VALUE_LITERAL_RE.match(value, start) is not None:
        return None

    if separator == ":" and not name_is_quoted:
        # A header value runs to the end of its line and can hold any character.
        end = _line_end(value, start)
    elif first in "'\"":
        # An opening quote that never closes, as in truncated text.
        end = len(value)
    else:
        bare = _NAMED_VALUE_BARE_RE.match(value, start)
        if bare is None:
            return None
        end = bare.end()
    return (start, end) if value[start:end].strip() else None


def _redact_named_values(value, config):
    """Redact the value that follows a sensitive name inside a string, keeping the name
    and the rest of the text."""
    if "=" not in value and ":" not in value:
        return value
    parts = []
    copied = pos = 0
    # A long string repeats a few names many times, as in a JSON list of records.
    sensitive_names = {}  # type: Dict[str, bool]
    while True:
        match = _NAMED_VALUE_NAME_RE.search(value, pos)
        if match is None:
            break
        # Resume at the value by default: it can hold a pair, as in `url: a?pw=b`.
        pos = match.end()
        name = match.group(2)
        is_sensitive = sensitive_names.get(name)
        if is_sensitive is None:
            is_sensitive = sensitive_names[name] = _name_matches_mask(
                name, config
            ) or _is_sensitive_exact_name(name, config)
        if not is_sensitive:
            continue
        span = _named_value_span(value, pos, match)
        if span is None:
            continue
        redact_start, redact_end = span
        parts.append(value[copied:redact_start])
        parts.append(CODE_VARIABLES_REDACTED_VALUE)
        copied = pos = max(redact_end, pos)
    if not parts:
        return value
    parts.append(value[copied:])
    return "".join(parts)


def _mask_string(value, config):
    """Apply the string masking policy: over-length cap, name/value patterns,
    entropy-based secret detection, then embedded `Authorization` and URL credentials."""
    if len(value) > _MAX_VALUE_LENGTH_FOR_PATTERN_MATCH:
        return CODE_VARIABLES_TOO_LONG_VALUE
    if _matcher_matches(value, config.mask):
        return CODE_VARIABLES_REDACTED_VALUE
    if config.detect_secrets and _looks_like_secret(value):
        return CODE_VARIABLES_REDACTED_VALUE
    return _redact_embedded_credentials(value, config)


def _safe_type_name(value):
    try:
        return type(value).__qualname__
    except Exception:
        return "unknown"


def _safe_repr(value, config):
    """Last-resort serialization for values we can't structurally decompose. Renders
    ``repr(value)`` but fails closed: redact entirely on any mask match, over-length
    repr, or a raising ``__repr__``."""
    try:
        rendered = repr(value)
    except Exception:
        return "<" + _safe_type_name(value) + ">"

    # Too long to scan, so we can't vouch for it -> redact it all.
    if len(rendered) > _MAX_VALUE_LENGTH_FOR_PATTERN_MATCH:
        return CODE_VARIABLES_REDACTED_VALUE
    if _matcher_matches(rendered, config.mask):
        return CODE_VARIABLES_REDACTED_VALUE
    # A __repr__ that is itself a bare secret would otherwise bypass detection.
    if config.detect_secrets and _looks_like_secret(rendered):
        return CODE_VARIABLES_REDACTED_VALUE
    return _redact_embedded_credentials(rendered, config)


def _extract_object_attrs(value):
    """Return a ``name -> value`` mapping of an object's attributes, or ``None`` for
    values that should be treated as opaque leaves (built-ins, slotted objects, empty
    ``__dict__``)."""
    if isinstance(value, type):
        # A class/type object itself, not an instance - nothing useful to traverse.
        return None
    try:
        if dataclasses.is_dataclass(value):
            return {f.name: getattr(value, f.name) for f in dataclasses.fields(value)}
        instance_dict = getattr(value, "__dict__", None)
    except Exception:
        return None
    if isinstance(instance_dict, dict) and instance_dict:
        # Copy so we never mutate the live object; keys here are attribute names.
        return dict(instance_dict)
    return None


# Method/function descriptor types excluded when scanning a class for sensitively-named
# members, so an object isn't redacted merely for having e.g. an `authenticate()` method.
_METHOD_MEMBER_TYPES = (
    types.FunctionType,
    types.BuiltinFunctionType,
    types.MethodType,
    types.MethodDescriptorType,
    types.WrapperDescriptorType,
    types.MethodWrapperType,
    types.ClassMethodDescriptorType,
    classmethod,
    staticmethod,
)


def _is_data_member(attr):
    """True for a class member that holds or produces a value (class attribute,
    ``@property``, descriptor) as opposed to a method or nested class."""
    return not isinstance(attr, type) and not isinstance(attr, _METHOD_MEMBER_TYPES)


def _masked_type_members(value, config):
    """Redact sensitively-named members declared on the object's type (class attributes,
    ``@property``, ``__slots__`` entries) which live on the class, not instance
    ``__dict__``. Only member *names* are read, never the getters."""
    if config.mask is None:
        return {}
    try:
        mro = type(value).__mro__
    except Exception:
        return {}
    masked = {}
    for klass in mro:
        for name, attr in klass.__dict__.items():
            if (
                isinstance(name, str)
                and name not in masked
                and _is_data_member(attr)
                and (
                    _matcher_matches(name, config.mask)
                    or _is_sensitive_exact_name(name, config)
                )
            ):
                masked[name] = CODE_VARIABLES_REDACTED_VALUE
    return masked


# A mapping can have several redacted keys, so each placeholder carries a number to
# keep the keys unique.
_REDACTED_KEY_TEMPLATE = "$$_posthog_redacted_key_{}_$$"

# A string key that matches a mask pattern is kept only when it has this shape. Text with
# other characters, such as `password=hunter2` or a SQL query, can hold the value itself.
_FIELD_NAME_RE = re.compile(r"[\w.\-]+")

_CIRCULAR_REF_VALUE = "<circular ref>"

# Markers that show a key probe could not vouch for every part of the key.
_KEY_PROBE_MARKERS = (
    CODE_VARIABLES_REDACTED_VALUE,
    CODE_VARIABLES_TOO_LONG_VALUE,
    _CIRCULAR_REF_VALUE,
)


def _redacted_key(result):
    """Return a placeholder key that no key already in ``result`` uses."""
    n = 0
    while (candidate := _REDACTED_KEY_TEMPLATE.format(n)) in result:
        n += 1
    return candidate


def _is_field_name(key, key_is_json_safe):
    """True when a key that matches a mask pattern names a field, so it is safe to keep.
    A number or None can't hold a credential, and a string must look like an identifier.
    Any other key reaches the output as a repr, which can embed field values."""
    if not key_is_json_safe:
        return False
    if isinstance(key, str):
        return _FIELD_NAME_RE.fullmatch(key) is not None
    return True


class _KeyProbeSeen:
    """The ``seen`` set for a key probe. The probe stops at every object that the
    traversal or an earlier probe visited, and its visits count against the same node
    budget. It records its visits under a separate tag, so an object that a key shares
    with a value is still masked in full where the value holds it."""

    _TAG = "key_probe"

    def __init__(self, seen):
        self._seen = seen

    def __contains__(self, obj_id):
        return obj_id in self._seen or (self._TAG, obj_id) in self._seen

    def add(self, obj_id):
        self._seen.add((self._TAG, obj_id))

    def __len__(self):
        return len(self._seen)


def _key_parts_fail_masking(key, config, seen, depth):
    """True when masking ``key`` as a value redacts any part of it, reaches an object
    that the traversal already visited, or raises. The quotes and brackets of a repr turn
    off the entropy check, so the parts are checked one by one. A part that was already
    visited is not checked again, so its text in the key's repr can't be vouched for."""
    probe_seen = seen if isinstance(seen, _KeyProbeSeen) else _KeyProbeSeen(seen)
    try:
        rendered = str(_mask_value(key, config, probe_seen, depth + 1))
    except Exception:
        return True
    return any(marker in rendered for marker in _KEY_PROBE_MARKERS)


def _mask_mapping(items, config, seen, depth):
    """Mask a sequence of ``(key, value)`` pairs into a dict. A key matching the mask
    redacts its value; surviving values recurse through ``_mask_value``. Keys are kept
    JSON-serializable, and a key whose own text can hold a secret is replaced by a
    placeholder, because the key text reaches the output as-is."""
    result: Dict[Any, Any] = {}
    for key, value in items:
        try:
            key_str = key if isinstance(key, str) else str(key)
        except Exception:
            # Without the key text, nothing shows whether the key names a secret, so
            # the value is redacted too.
            result[_redacted_key(result)] = CODE_VARIABLES_REDACTED_VALUE
            continue
        out_key, key_is_json_safe = _mapping_key(key, key_str)
        if len(key_str) > _MAX_VALUE_LENGTH_FOR_PATTERN_MATCH:
            # Too long to scan, so the key text can't be vouched for either.
            result[_redacted_key(result)] = CODE_VARIABLES_TOO_LONG_VALUE
            continue
        key_matches_mask = _name_matches_mask(
            key_str, config
        ) or _is_sensitive_exact_name(key, config, value)
        out_key = _mask_mapping_key(
            key,
            key_str,
            key_is_json_safe,
            out_key,
            key_matches_mask,
            result,
            config,
            seen,
            depth,
        )
        if out_key in result:
            # Two keys can end up with the same text, for example URLs that differ only in
            # their credentials. A placeholder keeps the later entry from overwriting.
            out_key = _redacted_key(result)
        if key_matches_mask:
            result[out_key] = CODE_VARIABLES_REDACTED_VALUE
        else:
            result[out_key] = _mask_value(value, config, seen, depth + 1)
    return result


def _mapping_key(key, key_str):
    if type(key) is str:
        return key, True
    # json.dumps only accepts str/int/float/bool/None keys; coerce anything else to
    # its string form so one exotic key can't make json.dumps fail. That string form
    # is a repr, which can embed field values, not only a name.
    key_is_json_safe = (
        key is None
        or isinstance(key, (str, int))  # bool is an int subclass
        or (isinstance(key, float) and math.isfinite(key))
    )
    out_key = key if key_is_json_safe else key_str
    return out_key, key_is_json_safe


def _mask_mapping_key(
    key,
    key_str,
    key_is_json_safe,
    out_key,
    key_matches_mask,
    result,
    config,
    seen,
    depth,
):
    if key_matches_mask and not _is_field_name(key, key_is_json_safe):
        # A name such as `password` is safe to keep, but other text that matches can
        # hold the value itself, e.g. `BasicAuth(login='u', password='...')`.
        out_key = _redacted_key(result)
    elif config.detect_secrets and _looks_like_secret(key_str):
        out_key = _redacted_key(result)
    elif not key_is_json_safe and _key_parts_fail_masking(key, config, seen, depth):
        out_key = _redacted_key(result)
    elif isinstance(out_key, str):
        out_key = _redact_embedded_credentials(out_key, config)
    return out_key


def _mask_value(value, config, seen=None, depth=0):
    """Turn any Python value into a JSON-safe, masked value. Single source of truth for
    what gets redacted; the result contains only JSON-native types so it can be handed
    straight to ``json.dumps``."""
    # Nothing to do only when every redaction toggle is off.
    if (
        config.mask is None
        and not config.mask_url_credentials
        and not config.detect_secrets
    ):
        return value

    # Exact-type fast paths for plain scalars, avoiding the isinstance ladder below.
    # Subclasses fall through to the isinstance checks, so output is unchanged.
    t = type(value)
    if t is str:
        return _mask_string(value, config)
    if t is int or t is bool:
        return value
    if t is float:
        # Non-finite floats (NaN/Infinity) are invalid JSON, so render them as strings.
        return _mask_float(value)
    if value is None:
        return value
    return _mask_non_plain_value(value, config, seen, depth)


def _mask_float(value):
    return value if math.isfinite(value) else str(value)


def _mask_non_plain_value(value, config, seen, depth):
    t = type(value)
    if t is not dict and t is not list and t is not tuple:
        # A scalar subclass (e.g. IntEnum, str subclass) - handle before traversing.
        if isinstance(value, str):
            return _mask_string(value, config)
        if isinstance(value, (bytes, bytearray)):
            return _mask_bytes(value, config)
        if isinstance(value, float) and not math.isfinite(value):
            return str(value)
        if isinstance(value, (bool, int, float)):
            return value
    return _mask_traversable_value(value, config, seen, depth)


def _mask_bytes(value, config):
    if len(value) > _MAX_VALUE_LENGTH_FOR_PATTERN_MATCH:
        return CODE_VARIABLES_TOO_LONG_VALUE
    # The quotes of a bytes repr turn off the entropy check, so the text is checked first.
    text = value.decode("latin-1")
    masked = _mask_string(text, config)
    if masked != text:
        return masked
    return _safe_repr(value, config)


def _mask_traversable_value(value, config, seen, depth):
    if depth >= _MAX_MASK_DEPTH:
        # Too deep to keep traversing; fail closed rather than repr (which could leak).
        return CODE_VARIABLES_TOO_LONG_VALUE

    if seen is None:
        seen = set()
    obj_id = id(value)
    if obj_id in seen:
        return _CIRCULAR_REF_VALUE
    seen.add(obj_id)

    if len(seen) > _MAX_TOTAL_NODES_TO_MASK:
        return CODE_VARIABLES_TOO_LONG_VALUE

    return _mask_collection_or_object(value, config, seen, depth)


def _mask_collection_or_object(value, config, seen, depth):
    if type(value) is dict or isinstance(value, dict):
        if len(value) > _MAX_COLLECTION_ITEMS_TO_SCAN:
            return CODE_VARIABLES_TOO_LONG_VALUE
        return _mask_mapping(value.items(), config, seen, depth)

    # namedtuples are tuples but their fields have names: traverse like an object (so a
    # field named `password` is caught) and emit a dict the encoder can serialize directly.
    if isinstance(value, tuple) and hasattr(value, "_fields"):
        return _mask_namedtuple(value, config, seen, depth)

    if isinstance(value, (list, tuple)):
        return _mask_sequence(value, config, seen, depth)
    if isinstance(value, _UNINDEXED_COLLECTION_TYPES):
        # Masked item by item, so a `(name, value)` item of `dict.items()` is a pair.
        return _mask_unindexed_collection(value, config, seen, depth)
    return _mask_object(value, config, seen, depth)


_ORDERED_DICT = OrderedDict()  # type: OrderedDict[Any, Any]

# Collections whose repr quotes each item, which turns off the entropy check.
_UNINDEXED_COLLECTION_TYPES = (
    set,
    frozenset,
    deque,
    type({}.keys()),
    type({}.values()),
    type({}.items()),
    type(_ORDERED_DICT.keys()),
    type(_ORDERED_DICT.values()),
    type(_ORDERED_DICT.items()),
)  # type: Tuple[type, ...]


def _mask_sequence(value, config, seen, depth):
    if len(value) > _MAX_COLLECTION_ITEMS_TO_SCAN:
        return CODE_VARIABLES_TOO_LONG_VALUE
    if len(value) == 2 and _is_masked_pair_name(value[0], config, value[1]):
        # A `(name, value)` or `[name, value]` pair such as an ASGI header: the name
        # redacts the value, as a mapping key would.
        masked_items = [
            _mask_value(value[0], config, seen, depth + 1),
            CODE_VARIABLES_REDACTED_VALUE,
        ]
    else:
        masked_items = [_mask_value(item, config, seen, depth + 1) for item in value]
    try:
        return type(value)(masked_items)
    except Exception:
        # A list/tuple subclass whose constructor rejects a single iterable; the items
        # are already masked, so fall back to a plain list.
        return masked_items


_PAIR_NAME_MAX_LENGTH = 64
_PAIR_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+")


def _is_masked_pair_name(name, config, value):
    if _is_sensitive_exact_name(name, config, value):
        return True
    if not isinstance(name, (str, bytes, bytearray)):
        return False
    if len(name) > _PAIR_NAME_MAX_LENGTH:
        return False
    if not isinstance(name, str):
        name = name.decode("latin-1")
    # A name is a short token. A credential that matches the mask, such as `sk_live_...`,
    # is an item of an ordinary two-item sequence.
    return (
        _PAIR_NAME_RE.fullmatch(name) is not None
        and _name_matches_mask(name, config)
        and not _looks_like_secret(name)
    )


def _mask_unindexed_collection(value, config, seen, depth):
    if len(value) > _MAX_COLLECTION_ITEMS_TO_SCAN:
        return CODE_VARIABLES_TOO_LONG_VALUE
    masked: Dict[str, Any] = {
        "items": [_mask_value(item, config, seen, depth + 1) for item in value]
    }
    maxlen = getattr(value, "maxlen", None)
    if isinstance(maxlen, int):
        masked["maxlen"] = maxlen
    masked["__class__"] = _safe_type_name(value)
    return masked


def _mask_namedtuple(value, config, seen, depth):
    fields = value._fields
    if len(fields) > _MAX_COLLECTION_ITEMS_TO_SCAN:
        return CODE_VARIABLES_TOO_LONG_VALUE
    items = tuple(value)
    if len(fields) == 2 and _is_masked_pair_name(items[0], config, items[1]):
        items = (items[0], CODE_VARIABLES_REDACTED_VALUE)
    masked = _mask_mapping(zip(fields, items), config, seen, depth)
    masked["__class__"] = _safe_type_name(value)
    return masked


def _mask_object(value, config, seen, depth):
    # Custom objects: traverse their real attributes so a field named e.g. `password` is
    # caught by name, rather than repr-scanning (which a custom __repr__ could relabel).
    attrs = _extract_object_attrs(value)
    if attrs is not None:
        if len(attrs) > _MAX_COLLECTION_ITEMS_TO_SCAN:
            return CODE_VARIABLES_TOO_LONG_VALUE
        masked = _mask_mapping(attrs.items(), config, seen, depth)
        masked["__class__"] = _safe_type_name(value)
        return masked

    # A custom __repr__ can expose secrets held on the *class* (class attribute, @property,
    # __slots__ entry) that attribute traversal never sees; redact those by name first.
    masked_members = _masked_type_members(value, config)
    if masked_members:
        masked_members["__class__"] = _safe_type_name(value)
        return masked_members

    # Opaque leaf (built-in/slotted/etc.): fall back to a fail-closed repr.
    return _safe_repr(value, config)


def _finalize(result, limiter, max_length):
    """Truncate to ``max_length`` and charge against the size budget; ``None`` when spent."""
    if len(result) > max_length:
        result = result[: max_length - 3] + "..."
    if not limiter.can_add(len(result)):
        return None
    limiter.add(len(result))
    return result


def _encode_variable(value, config, limiter):
    """Format one already-masked variable for the wire: finite numbers stay raw JSON
    numbers, everything else becomes a string. ``None`` when the size budget is spent."""
    try:
        safe = _mask_value(value, config)

        return _encode_masked_variable(safe, config, limiter)
    except Exception:
        # Fail closed: even if json.dumps chokes, re-render through the masking-aware repr.
        try:
            rendered = _safe_repr(value, config)
        except Exception:
            rendered = f"<{_safe_type_name(value)}>"
        return _finalize(rendered, limiter, config.max_length)


def _encode_masked_variable(safe, config, limiter):
    if safe is None:
        result = "None"
    elif isinstance(safe, bool):
        result = str(safe)
    elif isinstance(safe, float) and not math.isfinite(safe):
        # Only reachable when masking is disabled; keep NaN/Infinity out of the JSON.
        result = str(safe)
    elif isinstance(safe, (int, float)):
        # Numbers are emitted as raw JSON numbers, so they skip string truncation.
        result_size = len(str(safe))
        if not limiter.can_add(result_size):
            return None
        limiter.add(result_size)
        return safe
    elif isinstance(safe, str):
        result = safe
    else:
        # `default` is a safety net for anything _mask_value left non-serializable.
        result = json.dumps(
            safe,
            default=lambda o: _safe_repr(o, config),
            allow_nan=False,
        )

    return _finalize(result, limiter, config.max_length)


def _is_simple_type(value):
    return isinstance(value, (type(None), bool, int, float, str))


def _add_variable(result, name, value, config, limiter):
    """Add one masked variable to ``result``; returns False when the budget is spent. A
    variable whose *name* matches the mask is redacted whole, value unread."""
    if _matcher_matches(name, config.mask) or _is_sensitive_exact_name(
        name, config, value
    ):
        if not limiter.can_add(len(CODE_VARIABLES_REDACTED_VALUE)):
            return False
        limiter.add(len(CODE_VARIABLES_REDACTED_VALUE))
        result[name] = CODE_VARIABLES_REDACTED_VALUE
        return True

    encoded = _encode_variable(value, config, limiter)
    if encoded is None:
        return False
    result[name] = encoded
    return True


def _serialize_frame_variables(frame, limiter, config):
    """Serialize one frame's locals into a ``name -> wire value`` dict. Scalars are
    emitted before complex values so the cheapest context survives a tight size budget."""
    try:
        local_vars = frame.f_locals.copy()
    except Exception:
        return {}

    simple: Dict[str, Any] = {}
    complex_: Dict[str, Any] = {}
    for name, value in local_vars.items():
        if _matcher_matches(name, config.ignore):
            continue
        (simple if _is_simple_type(value) else complex_)[name] = value

    result: Dict[str, Any] = {}
    for name in sorted(simple):
        if not _add_variable(result, name, simple[name], config, limiter):
            return result
    for name in sorted(complex_):
        if not _add_variable(result, name, complex_[name], config, limiter):
            return result
    return result


def serialize_code_variables(
    frame,
    limiter,
    mask_patterns=None,
    ignore_patterns=None,
    max_length=1024,
    mask_url_credentials=True,
    detect_secrets=DEFAULT_CODE_VARIABLES_DETECT_SECRETS,
):
    """Serialize a single frame's locals. Convenience wrapper that builds a one-off config;
    the hot path builds the config once - see ``attach_code_variables_to_frames``."""
    config = _MaskingConfig.build(
        mask_patterns=mask_patterns,
        ignore_patterns=ignore_patterns,
        mask_url_credentials=mask_url_credentials,
        detect_secrets=detect_secrets,
        max_length=max_length,
    )
    return _serialize_frame_variables(frame, limiter, config)


def try_attach_code_variables_to_frames(
    all_exceptions,
    exc_info,
    mask_patterns,
    ignore_patterns,
    mask_url_credentials=True,
    detect_secrets=DEFAULT_CODE_VARIABLES_DETECT_SECRETS,
):
    try:
        attach_code_variables_to_frames(
            all_exceptions,
            exc_info,
            mask_patterns,
            ignore_patterns,
            mask_url_credentials,
            detect_secrets,
        )
    except Exception:
        pass


def attach_code_variables_to_frames(
    all_exceptions,
    exc_info,
    mask_patterns,
    ignore_patterns,
    mask_url_credentials=True,
    detect_secrets=DEFAULT_CODE_VARIABLES_DETECT_SECRETS,
):
    exc_type, exc_value, traceback = exc_info

    if traceback is None:
        return

    tb_frames = list(iter_stacks(traceback))

    if not tb_frames:
        return

    # Compile patterns once for the whole capture and share one budget across all frames.
    config = _MaskingConfig.build(
        mask_patterns=mask_patterns,
        ignore_patterns=ignore_patterns,
        mask_url_credentials=mask_url_credentials,
        detect_secrets=detect_secrets,
    )
    limiter = VariableSizeLimiter()

    for exception in all_exceptions:
        stacktrace = exception.get("stacktrace")
        if not stacktrace or "frames" not in stacktrace:
            continue

        for serialized_frame, tb_item in zip(stacktrace["frames"], tb_frames):
            if not serialized_frame.get("in_app"):
                continue

            variables = _serialize_frame_variables(tb_item.tb_frame, limiter, config)
            if variables:
                serialized_frame["code_variables"] = variables
