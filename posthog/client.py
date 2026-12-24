import atexit
import hashlib as _hashlib
import inspect
import json
from contextlib import contextmanager
import logging
import math
import os
import re
import sys
import threading
import time
import warnings
import weakref
import zoneinfo
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone, tzinfo
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Set,
    Tuple,
    Union,
    cast,
)
from uuid import UUID, uuid4

from typing_extensions import Unpack

from ._ai_content_removal import fit_ai_event, serialized_properties_size
from ._event_limit import (
    AI_MAX_EVENT_BYTES_CEILING,
    AiEventCap,
    EventLimit,
    FixedEventLimit,
)
from posthog._async_utils import (
    _BackgroundEventLoopRunner,
    _BlockingCallRunner,
    _CallExpiredBeforeStart,
    _EarlierCallRunning,
)
from posthog._disabled_lane_queue import _DisabledLaneQueue
from posthog.args import (
    ID_TYPES,
    ExceptionArg,
    OptionalCaptureArgs,
    OptionalSetArgs,
    _PinnedProperties,
)
from posthog.metrics_capture import (
    _DEFAULT_FLUSH_INTERVAL_SECONDS,
    PostHogMetrics,
    _validated_before_send,
    _validated_flush_interval,
)
from posthog.tracing._config import resolve_traces_config
from posthog.tracing._drops import DropLog
from posthog.tracing._export import SpanExporter
from posthog.tracing._otlp import host_resource_attributes
from posthog.tracing._pipeline import PostHogTraces
from posthog.tracing.span import Span
from posthog.tracing._span import inert_span as _inert_span
from ._ai_trace_sample_rate import (
    _resolve_ai_trace_sample_rate,
    _sample_ai_trace_event,
)
from posthog.capture_compression import (
    CaptureCompression,
    _resolve_capture_ai_compression,
    _resolve_capture_compression,
)
from posthog.capture_event import (
    _EventDefaults,
    _build_event_defaults,
    _event_options,
    _fill_event_defaults,
    _merge_groups,
    _resolve_event_uuid,
)
from posthog.capture_send import (
    _CAPTURE_AI_V1_PATH,
    _CAPTURE_V1_PATH,
    _capture_loss_message,
    _send_v1_batch,
)
from .consumer import AI_MAX_MSG_SIZE as AI_MAX_MSG_SIZE  # a public name here
from .consumer import MAX_MSG_SIZE, Consumer, _DrainSignal
from posthog.contexts import (
    _get_current_context,
    _get_active_span_context,
    get_capture_exception_code_variables_context,
    get_code_variables_detect_secrets_context,
    get_code_variables_ignore_patterns_context,
    get_code_variables_mask_patterns_context,
    get_code_variables_mask_url_credentials_context,
    get_context_device_id,
    get_context_distinct_id,
    get_context_session_id,
    get_context_options as _context_get_context_options,
    get_tags as _context_get_tags,
    identify_context as _context_identify_context,
    _scoped as _context_scoped,
    new_context,
    set_context_device_id as _context_set_context_device_id,
    set_context_option as _context_set_context_option,
    set_context_session as _context_set_context_session,
    tag as _context_tag,
)
from posthog.emails import Emails, _client_emails, _no_op, _validate_options
from posthog.exception_capture import ExceptionCapture
from posthog._logging import _configure_posthog_logging
from posthog.exception_utils import (
    DEFAULT_CODE_VARIABLES_DETECT_SECRETS,
    DEFAULT_CODE_VARIABLES_IGNORE_PATTERNS,
    DEFAULT_CODE_VARIABLES_MASK_PATTERNS,
    DEFAULT_CODE_VARIABLES_MASK_URL_CREDENTIALS,
    exc_info_from_error,
    exception_is_already_captured,
    exceptions_from_error_tuple,
    _exception_level,
    _get_current_otel_span_properties,
    handle_in_app,
    mark_exception_as_captured,
    _without_reserved_exception_properties,
    try_attach_code_variables_to_frames,
)
from posthog.feature_flag_evaluations import (
    FeatureFlagEvaluations,
    _LocalDetailsFlagRecord,
    _LocalFlagRecord,
    _EvaluatedFlagRecord,
    _RemoteFlagRecord,
    _FeatureFlagEvaluationsHost,
)
from posthog.feature_flags import (
    InconclusiveMatchError,
    RequiresServerEvaluation,
    _compute_flag_locally,
    _FlagEvaluationContext,
    _get_definition_unresolved_reason,
    _is_config_version_1,
    _mark_known_absent_properties,
    _validate_known_absent_keys,
    _without_known_absent_markers,
    match_feature_flag_properties as match_feature_flag_properties,
    resolve_bucketing_value as resolve_bucketing_value,
)
from ._feature_flags_v2 import (
    _evaluate_definition,
    _match_value_has_no_payload as _v2_match_value_has_no_payload,
    _parse_definitions,
    _ParsedDefinition,
    _unresolved_reason as _v2_unresolved_reason,
)
from posthog.flag_definition_cache import (
    FlagDefinitionCacheData,
    FlagDefinitionCacheProvider,
)
from posthog.poller import Poller
from posthog.release_id import _resolve_release_id
from posthog.request import (
    APIError,
    DatetimeSerializer as _DatetimeSerializer,
    QuotaLimitError,
    RequestsConnectionError,
    RequestsTimeout,
    determine_server_host,
    flags,
    get,
    normalize_host,
    remote_config,
    reset_sessions,
)
from .types import (
    _parse_flag_payload,
    FeatureFlag,
    FeatureFlagError,
    FeatureFlagEvaluationRuntime,
    FeatureFlagResult,
    FlagMetadata,
    FlagsAndPayloads,
    FlagsResponse,
    FlagValue,
    SendFeatureFlagsOptions,
    UnresolvedFlagReason,
    _has_untyped_flag_records,
    _UNTYPED_FLAGS_RESPONSE_MESSAGE,
    normalize_flags_response,
    to_flags_and_payloads,
    to_payloads,
    to_values,
)
from posthog.utils import (
    _uuid7,
    FlagCache,
    RedisFlagCache,
    SizeLimitedDict,
    clean,
    _normalize_timestamp,
    _rfc3339_timestamp,
    _is_personal_api_key,
    _drop_unsendable_event,
    _log_before_send_bad_return,
    _log_before_send_error,
    guess_timezone as guess_timezone,
    system_context,
)
from posthog.version import VERSION
from .workload_identity import (
    WorkloadIdentity,
    _create_token_source,
    _WorkloadTokenSource,
)


from queue import Empty, Full, Queue


_configure_posthog_logging()

# Also bounds each workload token exchange attempt, token source included. The
# exchange runs before the definitions request, so a load that exchanges can
# take up to twice this.
_FLAG_DEFINITIONS_TIMEOUT_SECONDS = 10


MAX_DICT_SIZE = 50_000
_ATEXIT_FLUSH_TIMEOUT_SECONDS = 1.0
# The final span flush shutdown() allows; a request already in flight may
# overrun it by up to the client's request timeout.
_TRACES_SHUTDOWN_FLUSH_SECONDS = 30.0
_MIN_POLL_INTERVAL_SECONDS = 5
_enable_local_evaluation_deprecation_logged = False
_DEFAULT_POLL_INTERVAL_SECONDS = 30
# One year. Larger values overflow timedelta and the poller's wait.
_MAX_POLL_INTERVAL_SECONDS = 365 * 24 * 60 * 60
# With polling disabled, reads retry a failed first definition load after this
# backoff, doubled after each further failure up to the maximum.
_DEFINITION_LOAD_RETRY_BACKOFF_SECONDS = 5
_MAX_DEFINITION_LOAD_RETRY_BACKOFF_SECONDS = 60
# Matches the flag definitions request timeout.
_DEFINITION_LOAD_WAIT_SECONDS = 10
_atexit_deadline: Optional[float] = None
# Marks a thread that is running a sync-mode `on_error`, so a capture that fails
# inside the callback logs instead of re-entering it.
_on_error_state = threading.local()
_atexit_deadline_lock = threading.Lock()


class _LocalEvaluationSnapshot(FlagDefinitionCacheData):
    flags_by_key: Dict[str, Any]
    flag_definition_version: int
    # The config version 2 definitions of ``flags``, parsed when they loaded.
    parsed_v2_definitions: Dict[str, _ParsedDefinition]
    # The project's timezone, or None when it is unknown.
    project_timezone: Optional[tzinfo]


# The field of the external definition cache that holds the definitions whose config
# version is not 1. ``flags`` keeps the version 1 definitions only, so a release that
# reads only ``flags`` never evaluates a definition it cannot read.
_V2_FLAGS_CACHE_FIELD = "flags_v2"

# Limit on each flag definition cache provider call, so a hung provider cannot
# block the poller, the first load or shutdown.
_FLAG_DEFINITION_CACHE_PROVIDER_TIMEOUT_SECONDS = 10.0


class _AbandonedAsyncProviderCallRunning(TimeoutError):
    """An async cache provider call that timed out is still being cancelled."""


class _MalformedFlagDefinitionCacheData(ValueError):
    """Cache provider data that is not a complete definition set."""


def _check_cached_flags(flags: Any, field: str) -> None:
    if not isinstance(flags, list):
        raise _MalformedFlagDefinitionCacheData(f"{field} is not a list")
    for flag in flags:
        if not isinstance(flag, dict):
            raise _MalformedFlagDefinitionCacheData(f"{field} has a non-dict item")
        key = flag.get("key")
        if not isinstance(key, str) or not key.strip():
            raise _MalformedFlagDefinitionCacheData(
                f"{field} has a flag without a non-blank string key"
            )
        # The definitions endpoint can serve a legacy flag's filters as null,
        # which evaluation reads as empty filters.
        if "filters" not in flag or not isinstance(flag["filters"], (dict, type(None))):
            raise _MalformedFlagDefinitionCacheData(
                f"{field} has a flag without a filters dict"
            )


def _validated_cache_data(data: Any) -> FlagDefinitionCacheData:
    """Cache provider data checked before anything is published, with a missing
    ``group_type_mapping`` or ``cohorts`` read as empty.

    Raises ``_MalformedFlagDefinitionCacheData`` with the reason otherwise.
    """
    if not isinstance(data, dict):
        raise _MalformedFlagDefinitionCacheData("data is not a dict")
    if "flags" not in data:
        raise _MalformedFlagDefinitionCacheData("flags is missing")
    _check_cached_flags(data["flags"], "flags")
    validated = dict(data)
    # A serializer can write an absent list as null, so a flags_v2 that isn't a
    # list counts as omitted rather than making the whole snapshot malformed.
    if isinstance(data.get(_V2_FLAGS_CACHE_FIELD), list):
        _check_cached_flags(data[_V2_FLAGS_CACHE_FIELD], _V2_FLAGS_CACHE_FIELD)
    else:
        validated.pop(_V2_FLAGS_CACHE_FIELD, None)
    for field in ("group_type_mapping", "cohorts"):
        if field not in data:
            validated[field] = {}
        elif not isinstance(data[field], dict):
            raise _MalformedFlagDefinitionCacheData(f"{field} is not a dict")
    return cast(FlagDefinitionCacheData, validated)


def _split_by_config_version(flags: List[Any]) -> Tuple[List[Any], List[Any]]:
    """The version 1 definitions and the others, each in their loaded order, as the
    definition cache stores them."""
    version_1: List[Any] = []
    others: List[Any] = []
    for flag in flags:
        (version_1 if _is_config_version_1(flag) else others).append(flag)
    return version_1, others


def _with_cached_v2_flags(data: FlagDefinitionCacheData) -> FlagDefinitionCacheData:
    """Cached definitions with the config version 2 definitions back in ``flags``."""
    v2_flags = cast(Mapping[str, Any], data).get(_V2_FLAGS_CACHE_FIELD)
    if not isinstance(v2_flags, list) or not v2_flags:
        return data
    return cast(FlagDefinitionCacheData, {**data, "flags": [*data["flags"], *v2_flags]})


class _ProjectTimezone(NamedTuple):
    """The project's timezone that loaded definitions carry."""

    # The IANA name the definitions give, kept for the definition cache.
    name: Optional[str]
    # The timezone that name resolves to here, or None when it is unknown.
    zone: Optional[tzinfo]


_UNKNOWN_TIMEZONE = _ProjectTimezone(None, None)


def _timezone_name(data: Mapping[str, Any]) -> Optional[str]:
    """The name in the ``timezone`` field of definitions, or None when it has none.

    A missing or empty name, or one that is not a string, is no name.
    """
    name = data.get("timezone")
    return name if isinstance(name, str) and name else None


def _read_project_timezone(data: Mapping[str, Any]) -> _ProjectTimezone:
    """The project's timezone that definitions carry in their ``timezone`` field.

    Without a name the timezone is unknown. So it is with a name that this host cannot
    resolve, for example without the ``tzdata`` package on Windows; such a name is
    kept for the definition cache, where another host may resolve it.
    """
    name = _timezone_name(data)
    if name is None:
        return _UNKNOWN_TIMEZONE
    try:
        zone: Optional[tzinfo] = zoneinfo.ZoneInfo(name)
    except Exception:
        zone = None
    return _ProjectTimezone(name, zone)


def _supports_lane_synchronization(queue) -> bool:
    return all(
        hasattr(queue, attribute)
        for attribute in (
            "mutex",
            "not_empty",
            "not_full",
            "all_tasks_done",
            "unfinished_tasks",
            "_qsize",
            "_get",
        )
    )


def _new_lane_queue(maxsize: int) -> Queue:
    """Return a safe queue, disabling the lane instead of raising on failure."""
    log = logging.getLogger("posthog")
    try:
        queue: Queue = Queue(maxsize)
    except Exception:
        log.exception(
            "Failed to initialize queue.Queue; disabling asynchronous capture for the lane"
        )
        return cast(Queue, _DisabledLaneQueue(maxsize))

    if _supports_lane_synchronization(queue):
        return queue

    monkey = sys.modules.get("gevent.monkey")
    if monkey is None:
        log.error(
            "queue.Queue lacks the synchronization interface required by PostHog "
            "and gevent.monkey is not loaded; disabling asynchronous capture for the lane"
        )
        return cast(Queue, _DisabledLaneQueue(maxsize))

    try:
        if not monkey.is_object_patched("queue", "Queue"):
            log.error(
                "queue.Queue lacks the synchronization interface required by PostHog "
                "but gevent does not report it as patched; disabling asynchronous "
                "capture for the lane"
            )
            return cast(Queue, _DisabledLaneQueue(maxsize))

        original_queue = monkey.get_original("queue", "Queue")
        queue = cast(Queue, original_queue(maxsize))
    except Exception:
        log.exception(
            "Failed to restore the original queue.Queue after gevent monkey-patching; "
            "disabling asynchronous capture for the lane"
        )
        return cast(Queue, _DisabledLaneQueue(maxsize))

    if _supports_lane_synchronization(queue):
        return queue

    log.error(
        "The queue.Queue restored after gevent monkey-patching lacks the synchronization "
        "interface required by PostHog; disabling asynchronous capture for the lane"
    )
    return cast(Queue, _DisabledLaneQueue(maxsize))


def _get_atexit_deadline() -> float:
    global _atexit_deadline
    with _atexit_deadline_lock:
        if _atexit_deadline is None:
            _atexit_deadline = time.monotonic() + _ATEXIT_FLUSH_TIMEOUT_SECONDS
        return _atexit_deadline


def _positive_config_value(
    name: str, value, *, integer: bool = False, maximum: Optional[int] = None
):
    """Return ``value`` if it is finite, positive and no larger than ``maximum``.

    Bad lane config is a programming error, so it raises instead of falling
    back to a default.
    """
    allowed = (int,) if integer else (int, float)
    if (
        isinstance(value, bool)
        or not isinstance(value, allowed)
        or not math.isfinite(value)
        or value <= 0
    ):
        kind = "integer" if integer else "number"
        raise ValueError(f"{name} must be a positive {kind}, got {value!r}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be at most {maximum}, got {value!r}")
    return value


def _explicit_distinct_id(passed) -> Optional[str]:
    """The caller's distinct id, or None when it is missing, empty or whitespace."""
    stringified = stringify_id(passed)
    if stringified and stringified.strip():
        return stringified
    return None


def get_identity_state(passed) -> tuple[str, bool]:
    """Returns the distinct id to use, and whether this is a personless event or not"""
    explicit = _explicit_distinct_id(passed)
    if explicit:
        return (explicit, False)

    context_id = get_context_distinct_id()
    if context_id:
        return (context_id, False)

    return (str(_uuid7()), True)


def _group_identify_distinct_id(passed, group_type, group_key) -> str:
    """The caller's id, else the context id, else one stable id per group.

    Ingestion creates a person for each new distinct id, so a random id
    would add a person on every call.
    """
    distinct_id, personless = get_identity_state(passed)
    if personless:
        return f"${group_type}_{group_key}"
    return distinct_id


def add_context_tags(properties):
    properties = dict(properties or {})
    current_context = _get_current_context()
    if current_context:
        context_tags = current_context.collect_tags()
        properties["$context_tags"] = set(context_tags.keys())
        # We want explicitly passed properties to override context tags
        context_tags.update(properties)
        properties = context_tags

    return _add_context_session_id(properties)


def _add_context_session_id(properties):
    if "$session_id" not in properties and get_context_session_id():
        properties["$session_id"] = get_context_session_id()
    return properties


def _context_tag_defaults() -> dict[str, Any]:
    """The current context's tags, as event property defaults."""
    current_context = _get_current_context()
    if not current_context:
        return {}
    context_tags = current_context.collect_tags()
    return {**context_tags, "$context_tags": set(context_tags.keys())}


def no_throw(default_return=None):
    """
    Decorator to prevent raising exceptions from public API methods.
    Note that this doesn't prevent errors from propagating via `on_error`.
    Exceptions will still be raised if the debug flag is enabled.

    Args:
        default_return: Value to return on exception (default: None)
    """

    def decorator(func):
        from functools import wraps

        @wraps(func)
        def wrapper(self, *args, **kwargs):
            try:
                return func(self, *args, **kwargs)
            except Exception as e:
                if self.debug:
                    raise e
                self.log.exception(f"Error in {func.__name__}: {e}")
                return default_return

        return wrapper

    return decorator


# Strict allowlist for minimal ``$feature_flag_called`` events, per the cross-SDK
# contract: everything else — customer-passed properties, super properties, context
# tags, and the richer parts of system context — is stripped from the
# fully-enriched properties dict. A listed key survives whichever source set it.
# Each group's comment says why its keys are kept.
_MINIMAL_FLAG_CALLED_EVENT_PROPERTIES: frozenset[str] = frozenset(
    {
        # Identity
        "$feature_flag",
        "$feature_flag_response",
        "$feature_flag_has_experiment",
        # Evaluation debug
        "$feature_flag_id",
        "$feature_flag_version",
        "$feature_flag_reason",
        "$feature_flag_request_id",
        "$feature_flag_evaluated_at",
        "$feature_flag_error",
        "locally_evaluated",
        # Correctness-required
        "$groups",
        "$process_person_profile",
        # Option sources: legacy properties move into options after this
        # allowlist runs, so dropping them would drop the option.
        "$cookieless_mode",
        "$ignore_sent_at",
        "$product_tour_id",
        # Linkage / SDK identity
        "$session_id",
        "$window_id",
        "$lib",
        "$lib_version",
        "$is_server",
        # Ingestion inputs. Ingestion reads $geoip_disable to decide whether to add
        # GeoIP properties. It fills $ip from the capture request only when the event
        # has none. That request comes from the app's server, not the visitor. In
        # cookieless mode, ingestion hashes $ip, $raw_user_agent, $host, $timezone
        # and $cookieless_extra into the distinct id and session id. It drops a
        # cookieless event that lacks $raw_user_agent, $ip or $host. The allowlist
        # keeps these keys, and $cookieless_mode above, whether or not the event is in
        # cookieless mode.
        "$geoip_disable",
        "$ip",
        "$raw_user_agent",
        "$host",
        "$timezone",
        "$cookieless_extra",
        # Static platform/runtime identity: cheap, low-cardinality dimensions kept
        # for platform/runtime breakdowns on flag-call debugging.
        "$os",
        "$os_version",
        "$os_distro",
        "$python_runtime",
        "$python_version",
    }
)

# A config version 2 event also keeps its attribution when minimized. Only those
# events use this wider allowlist, so a config version 1 event is trimmed as before,
# even when super properties happen to use these names.
_MINIMAL_V2_FLAG_CALLED_EVENT_PROPERTIES: frozenset[str] = (
    _MINIMAL_FLAG_CALLED_EVENT_PROPERTIES
    | {
        "$feature_flag_config_version",
        "$feature_flag_reason_code",
        "$feature_flag_rule_id",
        "$feature_flag_rule_type",
        "$feature_flag_variant_key",
    }
)


def _parse_has_experiment(value: Any) -> Optional[bool]:
    """Server-reported experiment linkage; anything but an explicit bool means unknown."""
    return value if isinstance(value, bool) else None


def _metadata_has_experiment(metadata: Any) -> Optional[bool]:
    """Server-reported experiment linkage from flag metadata; ``None`` when absent
    (e.g. ``LegacyFlagMetadata``, which doesn't carry the field)."""
    return metadata.has_experiment if isinstance(metadata, FlagMetadata) else None


# The reason code and rule type of the one outcome that sends ``$experiment_exposure``:
# a variant assigned by an experiment rule.
_EXPERIMENT_SPLIT_REASON = "experiment_split"
_EXPERIMENT_RULE_TYPE = "experiment"

# The reason codes of a config version 2 record that report the rule that produced
# the result, and the rule types each one allows. Any other reason code, and any
# failed record, reports no rule, even if the record names one.
_RULE_TYPES_BY_REASON_CODE: Dict[str, FrozenSet[str]] = {
    "targeting_match": frozenset({"targeted_release", "percentage_rollout"}),
    _EXPERIMENT_SPLIT_REASON: frozenset({_EXPERIMENT_RULE_TYPE}),
    "rollout_miss": frozenset({"percentage_rollout", _EXPERIMENT_RULE_TYPE}),
    "experiment_paused": frozenset({_EXPERIMENT_RULE_TYPE}),
    "holdout": frozenset({_EXPERIMENT_RULE_TYPE}),
}

# Properties a super property must not add to, or change on, a config version 2
# ``$feature_flag_called``: the attribution, which is set again from the record
# after super properties are merged, and the fields such an event never carries.
# The flag identity of the read is set again with the attribution.
_V2_FLAG_CALLED_PINNED = frozenset(
    {
        "$feature_flag_config_version",
        "$feature_flag_reason_code",
        "$feature_flag_rule_id",
        "$feature_flag_rule_type",
        "$feature_flag_variant_key",
        "$feature_flag_reason",
        "$feature_flag_forced_variant",
        "$feature_flag_experiment_id",
    }
)

# Properties an ``$experiment_exposure`` never carries, even from a super property.
_EXPOSURE_FORBIDDEN = frozenset(
    {
        "$feature_flag_config_version",
        "$feature_flag_reason_code",
        "$feature_flag_rule_type",
        "$experiment_exposure_source",
        "$feature_flag_experiment_id",
        "$feature_flag_forced_variant",
    }
)

# ``$experiment_exposure`` copies these from the ``$feature_flag_called`` of the same
# read, when it has them.
_EXPOSURE_PROPERTIES_FROM_FLAG_CALLED = (
    "$feature_flag_id",
    "$feature_flag_version",
    "$feature_flag_request_id",
    "$feature_flag_evaluated_at",
)


def _v4_field(record: Any, name: str) -> Any:
    """Read a ``/flags?v=4`` field of a parsed flag record or its metadata, such as
    ``failed`` or ``config_version``.

    These fields stay private, as ``_failed``, ``_config_version`` and so on, until
    the typed flag accessors make them public under their wire names. Either spelling
    is read, so the two changes can land in either order.
    """
    return getattr(record, name, getattr(record, f"_{name}", None))


# The rule ID's wire format: a hyphenated UUID, as the contract's event schemas
# require.
_UUID_PATTERN = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def _is_uuid(value: Any) -> bool:
    return isinstance(value, str) and _UUID_PATTERN.fullmatch(value) is not None


class _RuleAttribution(NamedTuple):
    """What a config version 2 flag record reports on its flag events."""

    reason_code: Optional[str]
    rule_id: Optional[str]
    rule_type: Optional[str]
    # Set only for a complete experiment split, the outcome that sends an exposure.
    variant_key: Optional[str]

    def flag_called_properties(self) -> Dict[str, Any]:
        properties: Dict[str, Any] = {"$feature_flag_config_version": 2}
        if self.reason_code is not None:
            properties["$feature_flag_reason_code"] = self.reason_code
        if self.rule_id is not None:
            properties["$feature_flag_rule_id"] = self.rule_id
        if self.rule_type is not None:
            properties["$feature_flag_rule_type"] = self.rule_type
        if self.variant_key is not None:
            properties["$feature_flag_variant_key"] = self.variant_key
        return properties


def _rule_attribution(details: Optional[FeatureFlag]) -> Optional[_RuleAttribution]:
    """Read the event attribution of a config version 2 flag record.

    Returns ``None`` for anything else: no record, an unreadable record, a config
    version 1 record, or a record from a server without typed values. Only the
    evaluation details are read, never the value a getter returned.

    The config version and reason code are always reported. The rule ID and rule
    type are reported together or not at all, only for a targeting match, a rollout
    miss, a paused experiment, a holdout and a complete experiment split, and only
    with a rule type the reason code allows (``_RULE_TYPES_BY_REASON_CODE``). A
    record with no rule ID, no rule type or another rule type, such as a targeting
    match that names an experiment rule, reports neither. A rule ID that is not a
    UUID counts as missing. So does a failed record or any other reason code,
    including one this SDK does not know, and a record with no reason code. The
    variant key is reported only for a complete experiment split: reason
    ``experiment_split``, rule type ``experiment``, a rule ID and a variant key (any
    string, including an empty one). A split without all of them is malformed. A
    record that reports no rule keeps its reason, reports no rule ID, rule type or
    variant, and sends no exposure. Its identity is never guessed from the value,
    the key or an earlier result.
    """
    if details is None or not isinstance(details.metadata, FlagMetadata):
        return None
    metadata = details.metadata
    if _v4_field(metadata, "config_version") != 2:
        return None
    reason_code = (details.reason.code if details.reason else None) or None
    allowed_rule_types = _RULE_TYPES_BY_REASON_CODE.get(reason_code or "")
    if _v4_field(details, "failed") is True or allowed_rule_types is None:
        return _RuleAttribution(reason_code, None, None, None)
    rule_id = _v4_field(metadata, "rule_id")
    rule_type = _v4_field(metadata, "rule_type")
    if not _is_uuid(rule_id) or rule_type not in allowed_rule_types:
        return _RuleAttribution(reason_code, None, None, None)
    if reason_code != _EXPERIMENT_SPLIT_REASON:
        # Only an experiment split assigns a variant.
        return _RuleAttribution(reason_code, rule_id, rule_type, None)
    variant_key = _v4_field(metadata, "variant_key")
    if not isinstance(variant_key, str):
        return _RuleAttribution(reason_code, None, None, None)
    return _RuleAttribution(reason_code, rule_id, rule_type, variant_key)


_flag_events_log = logging.getLogger("posthog")

# Guards the check and the reservation of config version 2 flag event dedupe keys on
# both clients. It is held only for the dict and set operations, never while an event
# is captured.
_flag_event_keys_lock = threading.Lock()


def _reinit_flag_event_keys_lock_after_fork() -> None:
    global _flag_event_keys_lock
    # A parent thread can hold the lock at fork time. Replace it, never acquire it.
    _flag_event_keys_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reinit_flag_event_keys_lock_after_fork)


def _reserve_dedupe_key(
    reported_by_distinct_id: Dict[Any, Any], distinct_id: Any, dedupe_key: Any
) -> Optional[Set[Any]]:
    """Reserve ``dedupe_key`` for ``distinct_id`` unless a read already holds it.

    The check and the reservation are one step, so when concurrent reads have the
    same key, only one of them gets it. Returns the set that now holds the key, for
    ``_capture_once``. Returns ``None`` when the key is already there: the event was
    reported, or another read is capturing it.
    """
    with _flag_event_keys_lock:
        reported = reported_by_distinct_id.get(distinct_id)
        if reported is None:
            reported = set()
            reported_by_distinct_id[distinct_id] = reported
        if dedupe_key in reported:
            return None
        reported.add(dedupe_key)
        return reported


def _capture_once(
    capture: Callable[..., Any],
    reported: Set[Any],
    dedupe_key: Any,
    event: str,
    **kwargs: Any,
) -> None:
    """Capture one flag event whose key ``_reserve_dedupe_key`` reserved, and keep
    the key unless capture failed.

    The key stays reserved while capture runs, so concurrent reads do not send the
    same event twice. It is released when capture raises, or returns ``None``
    because the event could not be queued (a full or closed queue, opt-out or a
    disabled client), so a later read tries again. An event that ``before_send``
    drops keeps its key: the application chose to drop it, and every later read
    would be dropped the same way. A failure is logged and never reaches the read.
    """
    before_send_drops: List[str] = []
    try:
        accepted = capture(
            event, _before_send_drops=before_send_drops, **kwargs
        ) is not None or bool(before_send_drops)
    except Exception:
        _flag_events_log.exception("[FEATURE FLAGS] Failed to capture %s", event)
        accepted = False
    if not accepted:
        with _flag_event_keys_lock:
            reported.discard(dedupe_key)


def _capture_flag_events(
    capture: Callable[..., Any],
    flag_calls_reported: Dict[Any, Any],
    exposures_reported: Dict[Any, Any],
    *,
    distinct_id: ID_TYPES,
    key: str,
    response: Optional[FlagValue],
    properties: Dict[str, Any],
    groups: Optional[Mapping[str, Union[str, int]]],
    capture_groups: Mapping[str, Any],
    disable_geoip: Optional[bool],
    has_experiment: Optional[bool],
    minimal_flag_called_events: bool,
    details: Optional[FeatureFlag],
    value_from_details: bool,
) -> None:
    """Send the flag events of one flag read: ``$feature_flag_called`` and, for an
    experiment split, ``$experiment_exposure``.

    Every read that sends flag events comes here, on both clients: the single-flag
    getters and the reads of an ``evaluate_flags()`` snapshot. Both events are built
    from ``details``, the parsed ``/flags`` record supplying the value or failure
    diagnostics, and the call's ``properties``; the flag is never evaluated again.

    ``$feature_flag_called`` is sent if the (distinct_id, flag, response, groups)
    tuple hasn't already been reported on this client. Group context is included so
    that group-scoped flags fire a separate event for each group a user is evaluated
    under. A config version 2 record supplying the value or failed-record diagnostics
    (``value_from_details``) adds its attribution to the event and to that tuple, so
    equal-valued A/A arms, successive experiments of one flag, and holdouts are each
    reported. Its reason code replaces the human-readable ``$feature_flag_reason``.
    A failed record keeps its config version and reason code, but no rule tuple or
    experiment exposure. Config version 1 events and reads reporting a successful
    caller override or stale cached value keep their existing attribution.

    ``has_experiment`` is the server-reported signal for whether the flag is linked
    to an experiment (``None`` when the server did not report it). When the
    server-controlled gate is on and the flag is known non-experiment, the event is
    trimmed to a strict allowlist; any missing signal sends the full legacy shape,
    and experiment-linked flags keep the full set for exposure analysis.

    ``minimal_flag_called_events`` is the gate as observed by the evaluation that
    produced ``response``, not a fresh read of client-wide state: both callers
    resolve it themselves (the snapshot pins it at construction; the single-flag
    path reads it from the specific local/remote source that produced the value) so
    a concurrent poller refresh or another ``/flags`` call can't reshape an event
    after the fact.

    ``$experiment_exposure`` is sent for a complete config version 2 experiment
    split whose record supplied the reported value (``value_from_details``), once
    per distinct ID, groups, flag, rule and variant. It has its own dedupe, so a
    ``$feature_flag_called`` already reported never suppresses it.

    Both config version 2 events are attempted independently: a failed capture of
    one does not stop the other, and keeps no dedupe key, so a later read tries
    again. An event that ``before_send`` drops keeps its key. Each key is reserved
    before its capture, in the same step as the check, so concurrent reads of one
    outcome send each event once. Their attribution is pinned after super properties
    are merged, so a super property can neither change it nor add a field the event
    never carries. The flag key, the response and the evaluation source are pinned
    the same way on both events, so the pair always reports the same read.
    Config version 1 events are sent and deduped as before.
    """
    groups_key = (
        tuple(sorted((str(k), str(v)) for k, v in groups.items())) if groups else ()
    )
    # A failed record still reports its config version and reason code. A successful
    # caller override or stale cached value has no config version 2 attribution.
    attribution = _rule_attribution(details) if value_from_details else None
    # What both config version 2 events report about the read itself. Each event
    # pins it, so a super property cannot make the pair disagree.
    flag_identity = {
        "$feature_flag": key,
        "$feature_flag_response": response,
        "locally_evaluated": properties.get("locally_evaluated") is True,
    }
    feature_flag_reported_key: Tuple[Any, ...] = (key, response, groups_key)
    if attribution is not None:
        feature_flag_reported_key += (2, *attribution)

    # The set this read records its $feature_flag_called key in, or None when the
    # read sends no $feature_flag_called.
    reported_flags: Optional[Set[Any]]
    if attribution is None:
        reported_flags = flag_calls_reported.get(distinct_id)
        if reported_flags is None:
            reported_flags = set()
            flag_calls_reported[distinct_id] = reported_flags
        if feature_flag_reported_key in reported_flags:
            reported_flags = None
    else:
        reported_flags = _reserve_dedupe_key(
            flag_calls_reported, distinct_id, feature_flag_reported_key
        )

    if reported_flags is not None:
        if attribution is not None:
            properties.pop("$feature_flag_reason", None)
            properties.update(attribution.flag_called_properties())
        # Record the server's experiment signal when known, so minimization's impact
        # can be measured by segmenting on it.
        if has_experiment is not None:
            properties["$feature_flag_has_experiment"] = has_experiment

        # Minimize iff the server-controlled gate is on AND the flag is known to have
        # no linked experiment. Any missing signal (gate absent, has_experiment
        # missing) fails safe to the full legacy shape.
        should_minimize = minimal_flag_called_events and has_experiment is False
        # Only thread the internal allowlist through when minimizing, so the
        # full-property path's capture() call signature stays unchanged.
        extra_capture_kwargs: Dict[str, Any] = {}
        if should_minimize:
            extra_capture_kwargs["_property_allowlist"] = (
                _MINIMAL_FLAG_CALLED_EVENT_PROPERTIES
                if attribution is None
                else _MINIMAL_V2_FLAG_CALLED_EVENT_PROPERTIES
            )

        if attribution is None:
            # Config version 1 events are sent and deduped as before.
            capture(
                "$feature_flag_called",
                distinct_id=distinct_id,
                properties=properties,
                groups=capture_groups,
                disable_geoip=disable_geoip,
                **extra_capture_kwargs,
            )
            reported_flags.add(feature_flag_reported_key)
        else:
            _capture_once(
                capture,
                reported_flags,
                feature_flag_reported_key,
                "$feature_flag_called",
                distinct_id=distinct_id,
                properties=properties,
                groups=capture_groups,
                disable_geoip=disable_geoip,
                _pinned_properties=_PinnedProperties(
                    _V2_FLAG_CALLED_PINNED,
                    {**attribution.flag_called_properties(), **flag_identity},
                ),
                **extra_capture_kwargs,
            )

    if attribution is None or attribution.variant_key is None:
        return

    # The value, request ID, evaluation time and evaluation source are left out, so
    # one assignment is one exposure however often it is read.
    exposure_key = (key, groups_key, 2, attribution.rule_id, attribution.variant_key)
    reported_exposures = _reserve_dedupe_key(
        exposures_reported, str(distinct_id), exposure_key
    )
    if reported_exposures is None:
        return

    exposure_properties: Dict[str, Any] = {
        name: properties[name]
        for name in _EXPOSURE_PROPERTIES_FROM_FLAG_CALLED
        if name in properties
    }
    exposure_identity = {
        **flag_identity,
        "$feature_flag_variant_key": attribution.variant_key,
        "$feature_flag_rule_id": attribution.rule_id,
    }
    exposure_properties.update(exposure_identity)
    _capture_once(
        capture,
        reported_exposures,
        exposure_key,
        "$experiment_exposure",
        distinct_id=distinct_id,
        properties=exposure_properties,
        groups=capture_groups,
        disable_geoip=disable_geoip,
        _pinned_properties=_PinnedProperties(_EXPOSURE_FORBIDDEN, exposure_identity),
    )


class _Lane:
    """A capture lane: a queue drained by its own consumer pool, posting to one endpoint.

    Internal and unexported. The client owns one lane per traffic class
    (analytics, AI) so each gets its own backpressure, flush cadence,
    per-event size cap, and wire protocol without lane-conditional branches
    in shared consumer code.
    """

    log = logging.getLogger("posthog")

    def __init__(
        self,
        *,
        name,
        api_key,
        host,
        on_error,
        max_queue_size,
        thread_count,
        send,
        flush_at,
        flush_interval,
        max_retries,
        timeout,
        historical_migration,
        endpoint,
        capture_compression,
        sdk_info,
        eager_start,
        size_limit: EventLimit,
    ):
        self.name = name
        self.api_key = api_key
        self.host = host
        self.on_error = on_error
        self.send = send
        self.flush_at = flush_at
        self.flush_interval = flush_interval
        self.max_retries = max_retries
        self.timeout = timeout
        self.historical_migration = historical_migration
        self.endpoint = endpoint
        self.size_limit = size_limit
        self.capture_compression = capture_compression
        self.sdk_info = sdk_info
        self._max_queue_size = max_queue_size
        self._thread_count = thread_count
        self._eager_start = eager_start
        self.queue: Queue = _new_lane_queue(max_queue_size)
        self.available = not isinstance(self.queue, _DisabledLaneQueue)
        self.consumers: List[Consumer] = []
        self._started = False
        self._closed = False
        self._active_sync_sends = 0
        self._start_lock = threading.Lock()
        self._sync_sends_done = threading.Condition(self._start_lock)
        self._drain_signal = _DrainSignal(self.queue)
        if eager_start and self.available:
            self.start()

    def _start_locked(self) -> None:
        if self._started or self._closed or not self.available:
            return
        for _ in range(self._thread_count):
            consumer = Consumer(
                self.queue,
                self.api_key,
                host=self.host,
                on_error=self.on_error,
                flush_at=self.flush_at,
                flush_interval=self.flush_interval,
                retries=self.max_retries,
                timeout=self.timeout,
                historical_migration=self.historical_migration,
                endpoint=self.endpoint,
                capture_compression=self.capture_compression,
            )
            consumer._size_limit = self.size_limit
            consumer._sdk_info = self.sdk_info
            consumer._set_drain_signal(self._drain_signal)
            self.consumers.append(consumer)

            if self.send:
                consumer.start()
        self._started = True

    def start(self):
        """Construct this lane's consumer pool, starting its threads when sending is enabled.

        Idempotent and thread-safe, so concurrent first captures start exactly
        one pool.
        """
        with self._start_lock:
            self._start_locked()

    def enqueue(self, msg) -> bool:
        """Atomically admit and queue `msg`, starting the lane on its first event."""
        with self._start_lock:
            if self._closed or not self.available:
                return False
            self._start_locked()
            try:
                self.queue.put(msg, block=False)
                return True
            except Full:
                return False

    def run_sync_if_open(self, send) -> bool:
        """Run a synchronous send admitted before closure, and report whether it ran."""
        with self._sync_sends_done:
            if self._closed:
                return False
            self._active_sync_sends += 1

        try:
            send()
        finally:
            with self._sync_sends_done:
                self._active_sync_sends -= 1
                if not self._active_sync_sends:
                    self._sync_sends_done.notify_all()
        return True

    def close(self) -> None:
        """Terminal: atomically refuse all future queue and sync admissions."""
        with self._start_lock:
            self._closed = True

    def wait_for_sync_sends(self) -> None:
        """Wait for synchronous sends admitted before close to finish."""
        with self._sync_sends_done:
            while self._active_sync_sends:
                self._sync_sends_done.wait()

    def _uploads_succeeded(self) -> int:
        return sum(consumer._uploads_succeeded for consumer in self.consumers)

    def _uploads_failed(self) -> int:
        return sum(consumer._uploads_failed for consumer in self.consumers)

    def flush(self, timeout_seconds: Optional[float]) -> None:
        """Block until this lane's queue drains, or until `timeout_seconds` elapse.

        Signals the consumers first so a partial batch is delivered now instead
        of waiting out `flush_at` / `flush_interval`.
        """
        queue = self.queue
        # Keep the request active only while this flush is waiting. This avoids
        # an empty flush changing how events captured after it are batched.
        self._drain_signal.request()
        try:
            size = queue.qsize()
            deadline = (
                None if timeout_seconds is None else time.monotonic() + timeout_seconds
            )
            # An on_error callback that captures keeps the queue from draining
            # while every send fails, so stop once uploads stop making progress.
            succeeded = self._uploads_succeeded()
            failed_since_progress = self._uploads_failed()
            while queue.unfinished_tasks:
                if self._uploads_succeeded() != succeeded:
                    succeeded = self._uploads_succeeded()
                    failed_since_progress = self._uploads_failed()
                elif self._uploads_failed() - failed_since_progress >= 2:
                    self.log.warning(
                        "%s lane flush stopped because uploads keep failing; %s items stay queued.",
                        self.name,
                        queue.unfinished_tasks,
                    )
                    return
                if deadline is None and not any(
                    consumer.is_alive() for consumer in self.consumers
                ):
                    self.discard_undrainable_queued_work()
                    break
                with queue.all_tasks_done:
                    if not queue.unfinished_tasks:
                        break
                    if deadline is None:
                        wait_seconds = 0.05
                    else:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            self.log.warning(
                                "%s lane flush ran out of budget (%.1fs granted) with %s items pending.",
                                self.name,
                                timeout_seconds,
                                queue.unfinished_tasks,
                            )
                            return
                        wait_seconds = min(0.05, remaining)
                    queue.all_tasks_done.wait(wait_seconds)

            # Note that this message may not be precise, because of threading.
            self.log.debug("successfully flushed about %s items.", size)
        finally:
            self._drain_signal.complete()

    def discard_undrainable_queued_work(self) -> None:
        """Balance queued work when this lane has no running sender."""
        if any(consumer.is_alive() for consumer in self.consumers):
            return

        dropped = 0
        while True:
            try:
                self.queue.get_nowait()
            except Empty:
                break
            self.queue.task_done()
            dropped += 1
        if dropped:
            self.log.warning(
                "%s lane discarded %d queued events because no consumer is running",
                self.name,
                dropped,
            )

    def join(self) -> None:
        """Pause this lane's consumers and wait for them to exit."""
        # Normal teardown bypasses the batching wait so a partial batch is sent.
        errors: list[Exception] = []
        drain_requested = False
        try:
            self._drain_signal.request()
            drain_requested = True
        except Exception as error:
            self.log.exception(
                "Failed to request %s lane drain during lifecycle cleanup", self.name
            )
            errors.append(error)

        for consumer in self.consumers:
            try:
                consumer._pause(drain=True)
            except Exception as error:
                self.log.exception(
                    "Failed to pause %s lane consumer during lifecycle cleanup",
                    self.name,
                )
                errors.append(error)
        for consumer in self.consumers:
            try:
                consumer.join()
            except RuntimeError:
                # consumer thread has not started
                pass
            except Exception as error:
                self.log.exception(
                    "Failed to join %s lane consumer during lifecycle cleanup",
                    self.name,
                )
                errors.append(error)
        try:
            self.discard_undrainable_queued_work()
        except Exception as error:
            self.log.exception(
                "Failed to discard queued %s lane work during lifecycle cleanup",
                self.name,
            )
            errors.append(error)
        if drain_requested:
            try:
                self._drain_signal.complete()
            except Exception as error:
                self.log.exception(
                    "Failed to complete %s lane drain during lifecycle cleanup",
                    self.name,
                )
                errors.append(error)

        if errors:
            raise errors[0]

    def reset_sync_send_state_after_fork(self) -> None:
        """Replace sync-send state inherited from threads that did not survive fork."""
        self._active_sync_sends = 0
        self._start_lock = threading.Lock()
        self._sync_sends_done = threading.Condition(self._start_lock)

    def rebuild_after_fork(self, *, closed: bool) -> None:
        """Replace fork-unsafe lane state in a forked child.

        Threads do not survive fork() and queue.Queue internal locks may be in
        an inconsistent state, so the queue, lock, and consumer pool are
        replaced. Inherited queue items are not retained as they'll be handled
        by the parent process's consumers. ``closed`` normalizes every lane to
        the client's fork-visible lifecycle state. An eager open lane restarts
        immediately; a lazy lane returns to not-started and restarts on next use.
        """
        self.queue = _new_lane_queue(self._max_queue_size)
        self.available = not isinstance(self.queue, _DisabledLaneQueue)
        self.reset_sync_send_state_after_fork()
        self._drain_signal = _DrainSignal(self.queue)
        self.size_limit.reinit_after_fork()
        self.consumers = []
        self._started = False
        self._closed = closed
        if self._eager_start and self.available:
            self.start()


def _follows_module_settings(client: Any) -> bool:
    """Whether module-level settings such as ``posthog.before_send`` apply to this client.

    They still apply after the application replaces the global client, because an
    integration keeps the client that it was built with.
    """
    _remember_global_client(client)
    return getattr(client, "_was_global", False) is True


def _remember_global_client(client: Any) -> None:
    """Keep the module-level settings on a global client that an integration takes.

    ``setup()`` marks the clients that it configures. An application can also set
    ``posthog.default_client`` itself.
    """
    from . import default_client

    if client is not None and client is default_client:
        client._was_global = True


def _disabled_by_module(client: Any) -> bool:
    from . import disabled

    return _follows_module_settings(client) and bool(disabled)


class Client(object):
    """
    This is the SDK reference for the PostHog Python SDK.
    You can learn more about example usage in the [Python SDK documentation](/docs/libraries/python).
    You can also follow [Flask](/docs/libraries/flask) and [Django](/docs/libraries/django)
    guides to integrate PostHog into your project.

    For long-running applications, create one client during application startup
    and reuse it for the lifetime of the process. This keeps background queues
    predictable and makes shutdown flushing straightforward. Multiple clients are
    still supported for intentional multi-project or multi-host setups.

    Examples:
        ```python
        from posthog import Posthog
        posthog = Posthog('<ph_project_api_key>', host='<ph_client_api_host>')
        posthog.debug = True
        if settings.TEST:
            posthog.disabled = True
        ```
    """

    log = logging.getLogger("posthog")
    _client_registry_lock = threading.Lock()
    _client_registry_pid = os.getpid()
    _client_registry: dict[tuple[str, str], weakref.WeakSet] = {}
    _duplicate_client_warnings: set[tuple[str, str]] = set()

    def __init__(
        self,
        project_api_key: str,
        host=None,
        *,
        debug=False,
        max_queue_size=10000,
        send=True,
        on_error=None,
        flush_at=100,
        flush_interval=5.0,
        max_retries=3,
        sync_mode=False,
        timeout: float = 15,
        thread=1,
        poll_interval: Optional[float] = 30,
        personal_api_key=None,
        disabled=False,
        disable_geoip=True,
        is_server=True,
        historical_migration=False,
        feature_flags_request_timeout_seconds: float = 3,
        feature_flags_request_max_retries=1,
        super_properties=None,
        super_options=None,
        enable_exception_autocapture=False,
        log_captured_exceptions=False,
        project_root=None,
        privacy_mode=False,
        before_send=None,
        flag_fallback_cache_url=None,
        enable_local_evaluation=True,
        flag_definition_cache_provider: Optional[FlagDefinitionCacheProvider] = None,
        capture_exception_code_variables=False,
        code_variables_mask_patterns=None,
        code_variables_ignore_patterns=None,
        code_variables_mask_url_credentials=None,
        code_variables_detect_secrets=None,
        in_app_modules: list[str] | None = None,
        enable_exception_autocapture_rate_limiting=False,
        exception_autocapture_bucket_size=ExceptionCapture.DEFAULT_BUCKET_SIZE,
        exception_autocapture_refill_rate=ExceptionCapture.DEFAULT_REFILL_RATE,
        exception_autocapture_refill_interval_seconds=ExceptionCapture.DEFAULT_REFILL_INTERVAL_SECONDS,
        capture_compression: Optional[Union[CaptureCompression, str]] = None,
        capture_ai_compression: Optional[Union[CaptureCompression, str]] = None,
        capture_ai_max_queue_size: int = 1000,
        capture_ai_timeout: float = 30,
        capture_ai_max_event_bytes: Optional[int] = None,
        secret_key=None,
        metrics: Optional[dict] = None,
        enable_full_ai_capture=False,
        capture_trace_context=False,
        _use_ai_lane=False,
        _enable_multimodal_capture=False,
        traces: Optional[dict] = None,
        app_host: Optional[str] = None,
        email_request_timeout_seconds: float = 15,
        email_request_max_retries: int = 2,
        migrated_from: Optional[str] = None,
        ai_trace_sample_rate: Optional[float] = None,
        workload_identity: Optional[WorkloadIdentity] = None,
    ):
        """
        Initialize a new PostHog client instance.

        Args:
            project_api_key: PostHog project API key/token.
            host: PostHog host. Defaults to the US ingestion endpoint when not
                set. App hosts such as ``https://us.posthog.com`` are mapped to
                the corresponding ingestion host.
            debug: Enable verbose SDK logging and re-raise errors from public
                API methods.
            max_queue_size: Maximum number of analytics events buffered before
                upload. AI events use ``capture_ai_max_queue_size``.
            send: If False, queueing succeeds but events are not sent.
            on_error: Optional callback ``(error, batch)`` invoked when an upload
                fails: by background consumers, or on the calling thread in
                ``sync_mode``. Capture failures arrive as ``CaptureError``.
                Without it, each failed batch logs one aggregate line. A capture
                that fails inside the callback logs that line instead of calling
                it again. Keep it short and non-blocking. Calling lifecycle
                methods directly is safe and deferred, but do not start another
                thread or task that calls ``flush()``, ``join()``, or
                ``shutdown()`` and then wait for it from the callback.
            flush_at: Number of queued events that triggers a batch upload.
            flush_interval: Maximum seconds a background consumer waits before
                flushing a partial batch.
            max_retries: Number of upload retries. Values below 0 are treated as 0.
            sync_mode: If True, send each event synchronously instead of using
                background worker threads. This blocks the calling thread; in
                asyncio applications such as FastAPI, use ``AsyncPosthog``
                instead.
            timeout: HTTP request timeout in seconds for event uploads.
            thread: Number of background consumer threads.
            poll_interval: Seconds between local feature flag definition refreshes.
                Defaults to 30. Values below 5, including negative values, are
                raised to 5 with a warning. ``0`` or ``None`` disables background
                polling; definitions still load once and ``load_feature_flags()``
                still refreshes them. A value that isn't a number, such as a
                string read from an environment variable, falls back to 30 with a
                warning, and a value above one year is lowered to one year.
            secret_key: A Personal API Key or Project Secret API Key, used to
                authenticate local feature flag evaluation, remote config
                payloads, and decrypted flag payloads. ``emails`` needs a
                Project Secret API Key with the ``transactional_email:write``
                scope to send, and ``transactional_email:read`` or
                ``transactional_email:write`` for ``emails.get``. Keep it on
                your server. For example,
                ``posthog.Client(project_api_key, secret_key="phs_...")``.
            personal_api_key: Deprecated alias for ``secret_key``. Still honored
                for backwards compatibility; prefer ``secret_key``, which also
                accepts a Project Secret API Key.
            workload_identity: A ``posthog.WorkloadIdentity`` that fetches local
                evaluation flag definitions with a short-lived PostHog token,
                which the client gets by exchanging the OIDC token the platform
                issues to the workload, such as a Kubernetes service account
                token. It enables local evaluation without ``secret_key`` and
                cannot be combined with ``secret_key`` or ``personal_api_key``,
                so ``get_remote_config_payload`` and ``emails`` are unavailable.
                Event capture and remote flag evaluation keep using the project
                API key. A failed exchange never stops flag evaluation. Raises
                ``ValueError`` for an invalid configuration.
            disabled: If True, disable captures and API requests. Useful in tests.
            disable_geoip: Whether to disable server-side GeoIP enrichment.
                Defaults to True. Events get ``$geoip_disable`` only when the
                event, context tags and ``super_properties`` leave it unset.
                Set ``disable_geoip=False`` (or ``$geoip_disable: False`` on the
                event) and pass ``$ip`` in event properties to geolocate from a
                client IP.
            is_server: Whether events are emitted from a server-side runtime.
                Defaults to True; set to False when using the SDK as a client/CLI
                so the device OS is attributed to the person normally. Events
                get ``$is_server`` only when the event, context tags and
                ``super_properties`` leave it unset.
            historical_migration: Mark events as historical migration imports.
                Pass past ``timestamp`` values on those ``capture()`` calls.
            feature_flags_request_timeout_seconds: Timeout in seconds for feature
                flag and remote config requests.
            feature_flags_request_max_retries: Number of retries for feature flag
                requests after network, transport, or timeout failures. Defaults
                to 1. Set to 0 to disable retries.
            app_host: Your PostHog app host, such as ``https://posthog.example.com``.
                ``emails`` sends there. Needed only when ``host`` is not PostHog
                Cloud, for example a reverse proxy, which must not receive the
                secret key, or a self-hosted PostHog. ``workload_identity`` also
                exchanges its tokens there, unless it sets its own
                ``exchange_host``. No other part of this client uses
                ``app_host``. Feature flag methods,
                such as ``get_feature_flag``, ``feature_enabled`` and
                ``evaluate_flags``, load flag definitions from ``host`` with
                ``secret_key``, even with ``enable_local_evaluation=False``, and
                ``get_remote_config_payload`` sends it to ``host`` too. With
                ``enable_local_evaluation=True``, a process forked after this
                client is created, such as a gunicorn or Celery worker, polls
                ``host`` with it. When ``host`` must not see the key, send email
                from a standalone ``posthog.emails.Emails(secret_key, host=app_host)``
                and leave ``secret_key`` off this client.
            email_request_timeout_seconds: Timeout in seconds for each email send
                request. Defaults to 15.
            email_request_max_retries: Number of retries for an email send after a
                network error, a rate limit, or an unavailable service. Defaults to 2.
                Set to 0 when a job runner already retries the send. See
                ``posthog.emails.Emails`` for which errors retry and the backoff.
            migrated_from: The email provider you moved from, such as
                ``"resend"``. ``emails`` sends it with every request.
            ai_trace_sample_rate: Optional sample rate between 0.0 and 1.0 for
                AI observability events (``$ai_*``). Events carrying a
                non-blank string ``$ai_trace_id`` (from the event, a context
                ``tag()`` or ``super_properties``) are sampled by trace id
                using deterministic SHA-1 hashing (matching feature flag
                bucketing) so that entire traces are either kept or dropped
                together. Events whose trace id is a number or boolean are
                always kept. Sampling runs before
                ``send_feature_flags`` evaluation and ``before_send``, so a
                dropped event makes no flag request and the hook never sees
                it. Kept events gain an ``$ai_trace_sample_rate`` property.
                Unset or 1.0 means no sampling. Can also be set via the
                ``POSTHOG_AI_TRACE_SAMPLE_RATE`` environment variable. Applies
                to events captured through ``Client`` (``capture()``,
                ``capture_ai()``, and provider wrappers); does not apply to
                ``posthog.ai.otel``, which exports spans directly via OTLP.
            super_properties: Properties for every captured event. They fill
                only keys the event leaves unset, before ``before_send`` runs.
                ``$set``, ``$set_once``, ``$groups`` and ``$group_set`` fill
                one level deep. An event's own properties and context tags
                override them, and ``before_send`` can change or remove them.
            super_options: Capture options for every captured event, such as
                ``{"cookieless_mode": True}``. They fill only options the event
                leaves unset, before ``before_send`` runs. An event's own
                ``options`` and context options override them, and
                ``before_send`` can change them. They never set
                ``process_person_profile`` on identify-style events, such as
                ``$identify`` or ``$set``, whose distinct ID the SDK did not
                generate: those default it to ``True``.
            enable_exception_autocapture: Automatically capture uncaught
                exceptions.
            log_captured_exceptions: Also log exceptions captured by error
                tracking.
            project_root: Root path used to determine in-app stack frames for
                captured exceptions. Defaults to the current working directory.
            privacy_mode: For AI observability, capture usage metadata without
                prompt inputs or outputs.
            enable_full_ai_capture: Capture full AI content in PostHog AI
                wrapper events: skips string truncation and passes media
                (base64/data URIs) through unredacted. ``privacy_mode`` always
                wins. Wrapper events use the AI capture endpoint whether or not
                this is set. Defaults to False.
            before_send: Optional callback that can modify or drop events before
                upload. Return ``None`` to drop an event. Context tags,
                context options, ``super_properties``, ``super_options`` and
                the values the SDK adds, such as ``$is_server``,
                ``$geoip_disable`` and ``$os``, fill in before it runs, so it
                can change or remove them. If ``before_send`` raises or returns a
                non-dict, the SDK logs the error and drops the event. A hook
                returning a new dict must copy ``event["options"]`` to preserve
                capture options.
            flag_fallback_cache_url: Optional feature flag fallback cache URL,
                such as ``memory://local/?ttl=300&size=10000`` or a Redis URL.
            enable_local_evaluation: Whether to poll feature flag definitions for
                local evaluation when ``secret_key`` is configured with a
                [personal API key](https://app.posthog.com/settings/user-api-keys) or
                [project secret API key](https://app.posthog.com/settings/environment-secret-api-keys),
                or ``workload_identity``, or when ``flag_definition_cache_provider``
                is configured. With ``secret_key`` or ``workload_identity``, ``False``
                only stops background polling; definitions
                still load on first use and flags are still evaluated locally.
                Deprecated: use ``poll_interval=0`` to stop polling. In 9.0.0,
                ``enable_local_evaluation=False`` will turn local evaluation off.
                A client with only ``flag_definition_cache_provider`` already
                evaluates nothing locally when it is ``False``.
            flag_definition_cache_provider: Optional external cache provider for
                sharing feature flag definitions across workers, such as in Redis,
                rather than polling in each worker. Without ``secret_key`` or
                ``workload_identity``, the client reads definitions only from this
                cache, and never asks the provider whether to fetch or makes a
                definitions request.
            capture_exception_code_variables: Capture local variable values on
                exception stack frames.
            capture_trace_context: When OpenTelemetry is installed and a valid span is
                active at capture time, add its trace and span IDs as ``$trace_id`` and
                ``$span_id`` properties to events captured with ``capture()`` and
                ``capture_ai()``, so they can be correlated with backend traces. They fill
                after context tags and ``super_properties``, before ``before_send``. A
                ``$trace_id`` or ``$span_id`` from the event, a context tag or
                ``super_properties`` stops the SDK adding either ID. Exception
                events (``capture_exception``) always attach these IDs regardless of this
                setting. Defaults to False.
            traces: Config dict for distributed tracing. Non-empty string values for
                ``service.name``, ``service.version`` and ``deployment.environment``
                in ``resource_attributes`` take precedence over ``service_name``,
                ``service_version`` and ``environment``, respectively. Options include
                ``service_name``, ``service_version``, ``environment``, ``resource_attributes``,
                ``flush_interval`` (5 s), ``max_queue_size`` (2048),
                ``max_export_batch_size`` (512), ``max_live_spans`` (10000),
                ``max_span_age`` (3600 s), ``max_attributes_per_span`` (128),
                ``max_events_per_span`` (128), ``max_attribute_value_length``
                (8192). ``before_span_send`` is a callable, or a
                list run in order, that receives each finished span as a dict
                (``trace_id``, ``span_id`` and ``parent_span_id`` are read-only)
                and returns it, edited, or ``None`` to drop it; a hook that
                raises drops the span. The span dict has ``name``, ``kind``,
                ``status``, ``attributes``, ``events``, ``start_time_ns``,
                ``end_time_ns``, ``trace_id``, ``span_id`` and
                ``parent_span_id``, and its attributes are plain Python values.
                The hook runs after ``posthogDistinctId`` and ``sessionId`` are
                attached, so it can scrub them. It must be a regular function.
                An ``async`` hook drops every span. In a list of hooks, the
                first one to return ``None`` stops the chain. An entry that
                isn't callable turns tracing off for the client. Past a
                per-span cap, the earliest attributes and events are kept and
                the span reports how many were dropped. ``posthogDistinctId``
                and ``sessionId`` don't count toward the attribute cap and are
                never dropped. ``max_attribute_value_length`` also applies to
                strings nested in lists and dictionaries. All caps are applied
                again after ``before_span_send``. Spans beyond
                ``max_queue_size`` are dropped. An invalid value falls back to
                its default with a warning. Tracing is off until this is
                provided. Spans export on a background timer even with
                ``sync_mode``; serverless handlers should call ``flush()``
                before returning. Defaults to None.
            code_variables_mask_patterns: Variable-name patterns to mask when
                capturing code variables. A few cookie, session and password
                names, such as ``cookie``, ``session`` and ``pw``, are also
                masked whenever this list is not empty.
            code_variables_ignore_patterns: Variable-name patterns to omit when
                capturing code variables.
            code_variables_mask_url_credentials: Scrub credentials embedded in
                URLs/DSNs (e.g. ``user:pass@host``) from captured code variables,
                regardless of the surrounding variable name. Defaults to True.
            code_variables_detect_secrets: Last-resort entropy-based detection that
                redacts high-entropy secret-looking values (API keys, tokens, strong
                passwords) sitting in innocuously-named variables, after the name and
                URL checks. Skips structured ids (UUIDs, ObjectIds, hashes). Defaults
                to True.
            in_app_modules: Module/package prefixes treated as in-app frames in
                captured exceptions.
            enable_exception_autocapture_rate_limiting: Rate limit
                autocaptured exceptions client-side with a token bucket per
                exception type. Disabled by default.
            exception_autocapture_bucket_size: Maximum burst of autocaptured
                exceptions allowed per exception type (token bucket size,
                clamped to 0-100).
            exception_autocapture_refill_rate: Tokens restored per refill
                interval for each exception type's bucket.
            exception_autocapture_refill_interval_seconds: Seconds between
                token refills for autocaptured exception rate limiting.
            capture_compression: Request-body compression for ``capture()``
                uploads. ``CaptureCompression.GZIP``, ``DEFLATE`` or ``ZSTD``
                (or the strings ``"gzip"``, ``"deflate"`` or ``"zstd"``).
                ``ZSTD`` needs ``pip install posthog[zstd]``. When omitted, the
                ``POSTHOG_CAPTURE_COMPRESSION`` env var is consulted, then no
                compression.
            capture_ai_compression: Request-body compression for
                ``capture_ai()`` uploads, set independently of
                ``capture_compression``. Defaults to no compression, and the
                env var does not apply. ``CaptureCompression.ZSTD`` suits large
                AI payloads.
            capture_ai_max_queue_size: Maximum number of AI events buffered
                before upload. Defaults to 1000, lower than ``max_queue_size``
                because AI events are much larger.
            capture_ai_timeout: Seconds allowed for one AI upload request.
                Defaults to 30, longer than ``timeout`` because AI batches are
                much larger.
            capture_ai_max_event_bytes: Largest serialized size, in bytes, of
                an AI event's properties you want the SDK to send, measured
                like PostHog's per-event AI cap. PostHog reports your
                project's cap on every response, and the SDK uses the smaller
                of the two. Before the first response, the SDK uses this value,
                or 12,000,000 when unset. Accepts 1 to 48,000,000. A larger
                event is sent without its content properties when that fits,
                and otherwise dropped with an error log.

        Examples:
            ```python
            from posthog import Posthog

            posthog = Posthog('<ph_project_api_key>', host='<ph_app_host>')
            ```

        Category:
            Initialization
        """
        # api_key: This should be the Team API Key (token), public
        self.api_key = (project_api_key or "").strip()

        self.on_error = on_error
        self.debug = debug
        self.send = send
        self.sync_mode = sync_mode
        self._lifecycle_lock = threading.Lock()
        self._lifecycle_condition = threading.Condition(self._lifecycle_lock)
        self._lifecycle_owner: Optional[threading.Thread] = None
        self._workers_joined = False
        self._join_cleanup_complete = False
        self._join_requested = False
        self._shutdown_requested = False
        self._shutdown_complete = False
        self._lifecycle_cleanup_failed = False
        self._deferred_lifecycle_thread_pending = False
        self._deferred_lifecycle_dirty = False
        self._lifecycle_callback_context: ContextVar[bool] = ContextVar(
            "posthog_lifecycle_callback", default=False
        )
        # Set while a metrics `before_send` hook runs: a flush it calls does not
        # start another autocapture export, which would run the hook again.
        self._skip_metrics_autocapture_flush: ContextVar[bool] = ContextVar(
            "posthog_skip_metrics_autocapture_flush", default=False
        )
        self._deferred_flush_lock = threading.Lock()
        self._deferred_flush_pending = False
        self._deferred_flush_followup = False
        self._deferred_flush_followup_timeout: Optional[float] = None
        self._deferred_flush_followup_metrics = False
        # Used for session replay URL generation - we don't want the server host here.
        self.raw_host = normalize_host(host)
        self.host = determine_server_host(host)
        self._duplicate_client_registry_key: Optional[tuple[str, str]] = None
        self.timeout = timeout
        self.max_retries = max(0, max_retries)
        self._feature_flags: Optional[list[Any]] = (
            None  # private variable to store flags
        )
        self.feature_flags_by_key: Optional[dict[str, Any]] = None
        self._parsed_v2_definitions: Dict[str, _ParsedDefinition] = {}
        self.group_type_mapping: Optional[dict[str, str]] = None
        self.cohorts: Optional[dict[str, Any]] = None
        self._property_matching_version = 1
        self._project_timezone = _UNKNOWN_TIMEZONE
        self.feature_flags_request_timeout_seconds = (
            feature_flags_request_timeout_seconds
        )
        self.feature_flags_request_max_retries = max(
            0, feature_flags_request_max_retries
        )
        self.poller: Optional[Poller] = None
        self._definition_load_clock: Callable[[], float] = time.monotonic
        self._definition_load_retry_lock = threading.Lock()
        self._definition_load_finished = threading.Condition(
            self._definition_load_retry_lock
        )
        self._definition_loads_in_flight = 0
        self._definition_loading_thread_ids: List[int] = []
        # Separate from feature_flags being set: a 401 or 402 clears definitions to
        # [] without loading any, and reads must keep retrying until one loads.
        self._definitions_loaded = False
        self._failed_definition_loads = 0
        self._next_definition_load_retry_at = 0.0
        self.distinct_ids_feature_flags_reported = SizeLimitedDict(MAX_DICT_SIZE, set)
        # $experiment_exposure dedupe, kept apart from $feature_flag_called's so that a
        # reported call never suppresses its exposure. Same bound and eviction.
        self._experiment_exposures_reported = SizeLimitedDict(MAX_DICT_SIZE, set)
        self.flag_fallback_cache_url = flag_fallback_cache_url
        self.flag_cache = self._initialize_flag_cache(flag_fallback_cache_url)
        self.flag_definition_version = 0
        # Until definitions load, only explicitly remote Redis results are shared.
        self._flag_definition_fingerprint = f"remote-only:{uuid4().hex}"
        if self.flag_cache:
            self.flag_cache._advance_generation(
                self.flag_definition_version, self._flag_definition_fingerprint
            )
        self._flags_etag: Optional[str] = None
        self._last_successful_flag_poll: Optional[datetime] = None
        self._flag_definition_fetch_generation = 0
        self._flag_definition_published_generation = 0
        self._flag_definition_cache_generation = 0
        self._flag_definition_publication_lock = threading.RLock()
        self._flag_definition_cache_write_lock = threading.RLock()
        # Flag key -> definition fingerprint of flags already warned about as never
        # resolvable locally, so each warning fires once until the definition changes.
        self._warned_unresolvable_flags: Dict[str, str] = {}
        # Definitions fingerprint of the last scan for never-resolvable flags.
        self._unresolvable_flags_fingerprint: Optional[str] = None
        self._flag_definition_cache_provider = flag_definition_cache_provider
        self._flag_definition_cache_provider_async_runner: Optional[
            _BackgroundEventLoopRunner
        ] = None
        self._flag_definition_cache_provider_async_runner_lock = threading.Lock()
        self._flag_definition_cache_provider_sync_runner = _BlockingCallRunner()
        self._flag_definition_cache_provider_closed = False
        self.disabled = (
            disabled or not self.api_key or _is_personal_api_key(self.api_key)
        )
        self.disable_geoip = disable_geoip
        self._metrics_config = metrics
        self._metrics: Optional[PostHogMetrics] = None
        self._metrics_lock = threading.Lock()
        self._traces_config: Any = traces
        self._traces: Optional[PostHogTraces] = None
        self._traces_lock = threading.Lock()
        # The active span, scoped to this client so two instances in one
        # process never parent to each other's spans.
        self._active_span_var: ContextVar[Optional[Span]] = ContextVar(
            "posthog_active_span", default=None
        )
        # `_use_ai_lane` / `_enable_multimodal_capture` are deprecated aliases.
        self.enable_full_ai_capture = (
            enable_full_ai_capture is True
            or _use_ai_lane is True
            or _enable_multimodal_capture is True
        )
        self.is_server = is_server
        self.historical_migration = historical_migration
        self._library_id = "posthog-python"
        self._library_version = VERSION
        self._sdk_info = f"{self._library_id}/{self._library_version}"
        self.capture_compression = _resolve_capture_compression(capture_compression)
        self.capture_ai_compression = _resolve_capture_ai_compression(
            capture_ai_compression
        )
        capture_ai_max_queue_size = _positive_config_value(
            "capture_ai_max_queue_size", capture_ai_max_queue_size, integer=True
        )
        capture_ai_timeout = _positive_config_value(
            "capture_ai_timeout", capture_ai_timeout
        )
        if capture_ai_max_event_bytes is not None:
            capture_ai_max_event_bytes = _positive_config_value(
                "capture_ai_max_event_bytes",
                capture_ai_max_event_bytes,
                integer=True,
                maximum=AI_MAX_EVENT_BYTES_CEILING,
            )
        self.super_properties = super_properties
        self.super_options = super_options
        # Release id from POSTHOG_RELEASE_ID, attached to every event. Resolved
        # here so the env var is read once per client.
        self._release_id = _resolve_release_id()
        self.enable_exception_autocapture = enable_exception_autocapture
        self.log_captured_exceptions = log_captured_exceptions
        self.enable_exception_autocapture_rate_limiting = (
            enable_exception_autocapture_rate_limiting
        )
        self.exception_autocapture_bucket_size = exception_autocapture_bucket_size
        self.exception_autocapture_refill_rate = exception_autocapture_refill_rate
        self.exception_autocapture_refill_interval_seconds = (
            exception_autocapture_refill_interval_seconds
        )
        self.exception_capture = None
        self.privacy_mode = privacy_mode
        self.enable_local_evaluation = enable_local_evaluation
        # Server-controlled gate for minimal $feature_flag_called events, read from
        # the /flags v2 response and the local-evaluation payload. False until the
        # server reports it, so full events are the fail-safe.
        self._minimal_flag_called_events: bool = False
        # Whether this client has logged that /flags sent records without typed values.
        self._logged_untyped_flags_response = False

        self.capture_trace_context = capture_trace_context
        self.capture_exception_code_variables = capture_exception_code_variables
        self.code_variables_mask_patterns = (
            code_variables_mask_patterns
            if code_variables_mask_patterns is not None
            else DEFAULT_CODE_VARIABLES_MASK_PATTERNS
        )
        self.code_variables_ignore_patterns = (
            code_variables_ignore_patterns
            if code_variables_ignore_patterns is not None
            else DEFAULT_CODE_VARIABLES_IGNORE_PATTERNS
        )
        self.code_variables_mask_url_credentials = (
            code_variables_mask_url_credentials
            if code_variables_mask_url_credentials is not None
            else DEFAULT_CODE_VARIABLES_MASK_URL_CREDENTIALS
        )
        self.code_variables_detect_secrets = (
            code_variables_detect_secrets
            if code_variables_detect_secrets is not None
            else DEFAULT_CODE_VARIABLES_DETECT_SECRETS
        )
        self.in_app_modules = in_app_modules
        self.ai_trace_sample_rate = _resolve_ai_trace_sample_rate(
            ai_trace_sample_rate, self.log
        )

        if project_root is None:
            try:
                project_root = os.getcwd()
            except Exception:
                project_root = None

        self.project_root = project_root

        if personal_api_key is not None and secret_key is None:
            warnings.warn(
                "`personal_api_key` is deprecated; use `secret_key` instead. "
                "`secret_key` accepts a Personal API Key or a Project Secret API Key.",
                DeprecationWarning,
                stacklevel=2,
            )
        elif secret_key is not None and personal_api_key is not None:
            self.log.warning(
                "[FEATURE FLAGS] Both `secret_key` and `personal_api_key` were "
                "provided; using `secret_key` and ignoring `personal_api_key`."
            )
        resolved_secret_key = secret_key if secret_key is not None else personal_api_key
        self.secret_key = (
            resolved_secret_key.strip()
            if isinstance(resolved_secret_key, str)
            else resolved_secret_key
        ) or None
        self.personal_api_key = self.secret_key
        _validate_options(
            email_request_timeout_seconds, email_request_max_retries, migrated_from
        )
        self.app_host = app_host
        self.workload_identity = workload_identity
        self._workload_tokens: Optional[_WorkloadTokenSource] = None
        if workload_identity is not None:
            self._workload_tokens = _create_token_source(
                workload_identity,
                secret_key=secret_key,
                personal_api_key=personal_api_key,
                app_host=app_host,
                host=self.host,
                timeout=_FLAG_DEFINITIONS_TIMEOUT_SECONDS,
            )
        self.email_request_timeout_seconds = email_request_timeout_seconds
        self.email_request_max_retries = email_request_max_retries
        self.migrated_from = migrated_from
        if debug:
            # Ensures that debug level messages are logged when debug mode is on.
            # Otherwise, defaults to WARNING level. See https://docs.python.org/3/howto/logging.html#what-happens-if-no-configuration-is-provided
            logging.basicConfig()
            self.log.setLevel(logging.DEBUG)
        else:
            self.log.setLevel(logging.WARNING)

        self.poll_interval = self._normalize_poll_interval(poll_interval)
        if (
            not self.enable_local_evaluation
            and self._has_local_evaluation_auth()
            and not self.disabled
        ):
            warnings.warn(
                "`enable_local_evaluation=False` only stops background polling of flag "
                "definitions and is deprecated for that use; use `poll_interval=0` instead. "
                "In posthog 9.0.0, `enable_local_evaluation=False` will turn local "
                "evaluation off and evaluate every flag remotely.",
                DeprecationWarning,
                stacklevel=2,
            )
            # Python hides DeprecationWarning outside __main__ by default.
            global _enable_local_evaluation_deprecation_logged
            if not _enable_local_evaluation_deprecation_logged:
                _enable_local_evaluation_deprecation_logged = True
                self.log.warning(
                    "[FEATURE FLAGS] enable_local_evaluation=False is deprecated for stopping polling; "
                    "use poll_interval=0 instead. In posthog 9.0.0 it will turn local evaluation off."
                )
        if (
            not self.disabled
            and self.enable_local_evaluation
            and self._has_local_evaluation_auth()
            and not self.poll_interval
        ):
            self.log.warning(
                "[FEATURE FLAGS] Automatic flag definition polling is disabled (poll_interval=%s); definitions refresh only when you call load_feature_flags().",
                self.poll_interval,
            )

        if not self.api_key:
            self.log.error(
                "api_key is empty after trimming whitespace; check your project API key"
            )
        elif _is_personal_api_key(self.api_key):
            self.log.error(
                "api_key is a personal API key (phx_...), not a project API key; "
                "PostHog is disabled. Use the project API key (phc_...)."
            )

        self._was_global = False
        self._setup_before_send: Any = None
        self._set_before_send(before_send)

        if self.enable_exception_autocapture:
            self.exception_capture = ExceptionCapture(
                self,
                rate_limiting_enabled=self.enable_exception_autocapture_rate_limiting,
                bucket_size=self.exception_autocapture_bucket_size,
                refill_rate=self.exception_autocapture_refill_rate,
                refill_interval_seconds=self.exception_autocapture_refill_interval_seconds,
            )

        if not sync_mode and send:
            # On program exit, allow the consumer threads to exit cleanly.
            # This prevents exceptions and a messy shutdown when the
            # interpreter is destroyed before the daemon threads finish
            # execution. Exit performs only a short best-effort flush; call
            # flush() or shutdown() explicitly when blocking completion matters.
            atexit.register(self._atexit)

        lane_defaults = dict(
            api_key=self.api_key,
            host=self.host,
            on_error=on_error,
            thread_count=thread,
            send=send,
            flush_at=flush_at,
            flush_interval=flush_interval,
            max_retries=self.max_retries,
            historical_migration=historical_migration,
            sdk_info=self._sdk_info,
        )
        self._analytics_lane = _Lane(
            name="analytics",
            **lane_defaults,
            max_queue_size=max_queue_size,
            timeout=timeout,
            endpoint=_CAPTURE_V1_PATH,
            size_limit=FixedEventLimit(MAX_MSG_SIZE),
            capture_compression=self.capture_compression,
            eager_start=not sync_mode,
        )
        # A separate endpoint keeps multi-MB AI events off the analytics caps.
        # Lazy start, so clients that never send AI events pay for no threads.
        self._ai_lane = _Lane(
            name="ai",
            **lane_defaults,
            max_queue_size=capture_ai_max_queue_size,
            timeout=capture_ai_timeout,
            endpoint=_CAPTURE_AI_V1_PATH,
            size_limit=AiEventCap(capture_ai_max_event_bytes, self.log),
            capture_compression=self.capture_ai_compression,
            eager_start=False,
        )
        self._lanes = [self._analytics_lane, self._ai_lane]

        self._metrics_autocapture: Optional[Any] = None
        self._metrics_autocapture_tried = False
        self._start_metrics_autocapture_once(metrics)

        if hasattr(os, "register_at_fork"):
            weak_self = weakref.ref(self)
            os.register_at_fork(
                after_in_child=lambda: Client._reinit_after_fork_weak(weak_self)
            )

        self._warn_if_duplicate_async_client()

    def _start_metrics_autocapture_once(self, metrics_config: Any) -> None:
        """Starts metrics autocapture when the ``metrics`` option asks for it. A
        client tries once, so a module-level ``setup()`` on each call does not
        start it again or repeat a warning."""
        autocapture = (
            metrics_config.get("autocapture")
            if isinstance(metrics_config, dict)
            else None
        )
        if not autocapture or self.disabled or self._metrics_autocapture_tried:
            return
        self._metrics_autocapture_tried = True
        self._metrics_autocapture = self._start_metrics_autocapture(
            metrics_config, autocapture if isinstance(autocapture, dict) else {}
        )
        # Sync mode has no exit hook for events; the window needs its own.
        if self._metrics_autocapture is not None and self.sync_mode and self.send:
            atexit.register(self._atexit_metrics_autocapture)

    def _start_metrics_autocapture(self, metrics_config: dict, areas: dict):
        # Imported here, so a client without autocapture never loads OpenTelemetry.
        from ._metrics_autocapture import start_metrics_autocapture

        resource_attributes = metrics_config.get("resource_attributes")
        resource_attributes = (
            dict(resource_attributes) if isinstance(resource_attributes, dict) else {}
        )
        for key, attribute in (
            ("service_version", "service.version"),
            ("environment", "deployment.environment"),
        ):
            if metrics_config.get(key) and attribute not in resource_attributes:
                resource_attributes[attribute] = metrics_config[key]
        weak_self = weakref.ref(self)
        before_send = _validated_before_send(metrics_config.get("before_send"))
        if before_send is not None:
            hook = before_send

            def run_as_callback(sample):
                # The hook runs while OpenTelemetry collects or records. As an
                # SDK callback, a flush() or shutdown() it calls is deferred, so
                # it does not wait for that same collection.
                client = weak_self()
                if client is None:
                    return hook(sample)
                callback_token = client._lifecycle_callback_context.set(True)
                skip_token = client._skip_metrics_autocapture_flush.set(True)
                try:
                    return hook(sample)
                finally:
                    client._skip_metrics_autocapture_flush.reset(skip_token)
                    client._lifecycle_callback_context.reset(callback_token)

            before_send = run_as_callback

        return start_metrics_autocapture(
            host=self.host,
            api_key=self.api_key,
            areas={
                "http": areas.get("http", True),
                "db": areas.get("db", True),
                "runtime": areas.get("runtime", True),
            },
            service_name=resource_attributes.get("service.name")
            or metrics_config.get("service_name"),
            resource_attributes=resource_attributes,
            is_enabled=lambda: (
                (client := weak_self()) is not None
                and not client.disabled
                and client.send
            ),
            export_interval_seconds=_validated_flush_interval(
                metrics_config.get("flush_interval", _DEFAULT_FLUSH_INTERVAL_SECONDS)
            ),
            before_send=before_send,
        )

    _emails: Optional[Emails] = None

    @property
    def emails(self) -> Emails:
        """
        Send transactional email from PostHog email templates or from content
        in your code, and read the status of each email sent with ``get``.

        Needs ``secret_key``, a project secret API key with the ``transactional_email:write``
        scope. Template sends need SDK 7.81.0 or later, and sends from code
        7.84.0 or later. Sends from code take ``headers`` and ``tags`` from
        8.10.0. ``Emails.send`` lists each field and the version it needs.
        Use 8.0.2 or later, because earlier versions call
        ``/api/projects/@current/...`` paths, which PostHog is removing.

        Sends go to ``app_host``, or to the PostHog Cloud app host of ``host``.
        For any other ``host``, such as a reverse proxy or a self-hosted
        PostHog, set ``app_host``, or each call raises ``EmailError`` with
        ``code`` ``missing_app_host``.

        Each request times out after ``email_request_timeout_seconds``, 15 by
        default. A send retries up to ``email_request_max_retries`` times, 2 by
        default, with the same idempotency key. ``Emails`` lists the errors it
        retries and the backoff. A disabled or shut-down client sends nothing.

        Examples:
            ```python
            client.emails.send(
                to="user@example.com",
                template_key="password-reset",
                subject="Reset your password",
                html=rendered_html,
                distinct_id="user_123",
                idempotency_key=f"password-reset-{reset_request_id}",
            )
            ```
        """
        if self._emails is None:
            self._emails = _client_emails(
                Emails,
                self.secret_key,
                self.host,
                lambda: self.disabled,
                lambda: None if self._shutdown_requested else _no_op,
                app_host=self.app_host,
                timeout=self.email_request_timeout_seconds,
                max_retries=self.email_request_max_retries,
                migrated_from=self.migrated_from,
            )
        return self._emails

    @property
    def queue(self) -> Queue:
        """The analytics lane's queue (kept for backwards compatibility)."""
        return self._analytics_lane.queue

    @property
    def consumers(self) -> Optional[List[Consumer]]:
        """Flat list of the lanes' consumers, analytics first (kept for backwards compatibility)."""
        if self.sync_mode:
            return None
        return [consumer for lane in self._lanes for consumer in lane.consumers]

    @property
    def _use_ai_lane(self) -> bool:
        """Deprecated alias for `enable_full_ai_capture`."""
        return self.enable_full_ai_capture

    @_use_ai_lane.setter
    def _use_ai_lane(self, value) -> None:
        self.enable_full_ai_capture = value is True

    @property
    def _enable_multimodal_capture(self) -> bool:
        """Deprecated alias for `enable_full_ai_capture`."""
        return self.enable_full_ai_capture

    @_enable_multimodal_capture.setter
    def _enable_multimodal_capture(self, value) -> None:
        self.enable_full_ai_capture = value is True

    def _warn_if_duplicate_async_client(self):
        if self.disabled or not self.send or self.sync_mode or not self.api_key:
            return

        registry_key = (self.api_key, self.host)
        should_warn = False

        with Client._client_registry_lock:
            clients = Client._client_registry.setdefault(
                registry_key, weakref.WeakSet()
            )
            has_existing_client = len(clients) > 0
            clients.add(self)
            self._duplicate_client_registry_key = registry_key

            if (
                has_existing_client
                and registry_key not in Client._duplicate_client_warnings
            ):
                Client._duplicate_client_warnings.add(registry_key)
                should_warn = True

        if should_warn:
            self.log.warning(
                "Multiple active PostHog clients detected for the same project "
                "API key and host. Reuse one Posthog instance per app or "
                "process when possible to avoid competing background queues "
                "and missed shutdown flushes. Multiple clients are supported "
                "when intentional."
            )

    def _unregister_duplicate_client(self):
        registry_key = self._duplicate_client_registry_key
        if registry_key is None:
            return

        with Client._client_registry_lock:
            clients = Client._client_registry.get(registry_key)
            if clients is not None:
                clients.discard(self)
                if not clients:
                    del Client._client_registry[registry_key]
                    Client._duplicate_client_warnings.discard(registry_key)

            self._duplicate_client_registry_key = None

    def _set_before_send(self, before_send):
        if callable(before_send):
            self.before_send = before_send
        elif before_send is not None:
            self.log.warning("before_send is not callable, it will be ignored")

    @property
    def before_send(self) -> Any:
        """The callback that can change or drop an event before the client sends it.

        This is the callback set on the client itself. Without one, the global client
        uses the module-level ``posthog.before_send`` as it is now. A replaced global
        client keeps the callback that it got from ``setup()``.
        """
        own = self.__dict__.get("before_send")
        if own is not None or not _follows_module_settings(self):
            return own
        from . import before_send as module_before_send, default_client

        from_setup = self._setup_before_send
        if self is not default_client:
            if "before_send" in self.__dict__:
                # The application cleared it, or another thread set it just now.
                return self.__dict__.get("before_send")
            if callable(from_setup):
                return from_setup
            if default_client is None or (
                (default_client.api_key, default_client.host)
                != (self.api_key, self.host)
            ):
                # The module-level callback can belong to another project or host now.
                return None
        if module_before_send is None:
            # Read again, because another thread can move the callback to the client.
            return self.__dict__.get("before_send")
        # An invalid callback doesn't turn off the one that works.
        return next(filter(callable, (module_before_send, from_setup)), None)

    @before_send.setter
    def before_send(self, before_send: Any) -> None:
        # Stored under the name of the property, so that `mock.patch.object` puts back
        # what was there, or deletes it. `False` or `""` also clears the callback.
        is_set = callable(before_send) or bool(before_send)
        self.__dict__["before_send"] = before_send if is_set else None

    @before_send.deleter
    def before_send(self) -> None:
        self.__dict__.pop("before_send", None)

    def _use_module_before_send(self, before_send: Any) -> None:
        """Replace the callback set on this client with the module-level one."""
        self._was_global = True
        self._setup_before_send = before_send
        # Not `del self.before_send`, which fails on a subclass with its own property.
        self.__dict__.pop("before_send", None)
        if before_send is not None and not callable(before_send):
            self.log.warning("before_send is not callable, it will be ignored")

    def new_context(self, fresh=False, capture_exceptions: Optional[bool] = None):
        """
        Create a new context for managing shared state. Learn more about [contexts](/docs/libraries/python#posthognew_context).

        Contexts store identity, session ID, options, and tags in ``contextvars``
        across calls and ``await``, then clear on exit. ``identify_context()``,
        ``tag()``, and ``set_context_*()`` silently do nothing outside a context.

        Args:
            fresh: Whether to create a fresh context that doesn't inherit from parent.
            capture_exceptions: Whether to automatically capture exceptions in this context. If omitted, defaults to this client's exception autocapture setting.

        Examples:
            ```python
            with client.new_context():
                client.identify_context('<distinct_id>')
                client.capture('event_name')
            ```

        Category:
            Contexts
        """
        return new_context(
            fresh=fresh, capture_exceptions=capture_exceptions, client=self
        )

    def scoped(self, fresh=False, capture_exceptions: Optional[bool] = None):
        """
        Decorator that creates a new context for the wrapped function using this client.

        Works on both sync and ``async def`` functions. Put ``scoped`` closest to
        the function when stacking decorators.

        Args:
            fresh: Whether to create a fresh context that doesn't inherit from parent.
            capture_exceptions: Whether to automatically capture exceptions in this context. If omitted, defaults to this client's exception autocapture setting.

        Category:
            Contexts
        """

        return _context_scoped(
            fresh=fresh, capture_exceptions=capture_exceptions, client=self
        )

    def tag(self, name: str, value: Any) -> None:
        """
        Add a tag to the current context.

        Every event and exception captured in this context includes this key-value
        pair in its ``properties``. Calling ``set()`` or ``set_once()`` in the
        context also saves active tags as person properties.

        If the same key appears in multiple places, explicit ``properties`` on the
        call win over context tags, and context tags win over ``super_properties``.

        Calls outside ``new_context()`` or ``@scoped()`` do nothing.

        Args:
            name: The tag key.
            value: The tag value.

        Category:
            Contexts
        """
        _context_tag(name, value)

    def get_tags(self) -> Dict[str, Any]:
        """
        Get all tags from the current context.

        Returns:
            Dict of all tags in the current context.

        Category:
            Contexts
        """
        return _context_get_tags()

    def set_context_option(self, key: str, value: Any) -> None:
        """
        Set a capture option for every event captured within the current context.

        Context options fill options an event leaves unset, before
        ``before_send`` runs, so the hook sees them. They override
        ``super_options``. An event's own ``options`` override them, and
        ``before_send`` can change them. They never set
        ``process_person_profile`` on identify-style events, such as
        ``$identify`` or ``$set``, whose distinct ID the SDK did not generate:
        those default it to ``True``.

        Args:
            key: The option name, such as ``"process_person_profile"``.
            value: The option value, sent as given.

        Category:
            Contexts
        """
        _context_set_context_option(key, value)

    def get_context_options(self) -> Dict[str, Any]:
        """
        Get all capture options from the current context.

        Returns:
            Dict of all capture options in the current context.

        Category:
            Contexts
        """
        return _context_get_context_options()

    def identify_context(self, distinct_id: str) -> None:
        """
        Identify the current context with a distinct ID.

        In Python SDK ``6.0.0`` and later, user identification uses the
        [contexts](/docs/libraries/python#posthognew_context) pattern rather than a
        separate ``identify()`` method.

        Call this method inside ``new_context()``, and every event, exception, flag
        evaluation, and span in that context is automatically tagged with this
        ``distinct_id``. Calls outside a context do nothing.

        Args:
            distinct_id: The distinct ID to associate with the current context and its children.

        Category:
            Contexts
        """
        _context_identify_context(distinct_id)

    def set_context_session(self, session_id: str) -> None:
        """
        Set the session ID for the current context.

        Session IDs must be valid UUIDv7 strings, such as ``X-POSTHOG-SESSION-ID``
        from PostHog JS.

        Args:
            session_id: The session ID to associate with the current context and its children.

        Category:
            Contexts
        """
        _context_set_context_session(session_id)

    def set_context_device_id(self, device_id: str) -> None:
        """
        Set the device ID for the current context.

        Args:
            device_id: The device ID to associate with the current context and its children.

        Category:
            Contexts
        """
        _context_set_context_device_id(device_id)

    @property
    def feature_flags(self):
        """
        Get the local evaluation feature flags.
        """
        return self._feature_flags

    @feature_flags.setter
    def feature_flags(self, flags):
        """
        Set the local evaluation feature flags.
        """
        flags = flags or []
        self._set_feature_flags(flags, _parse_definitions(flags))
        self._definitions_loaded = True

    @property
    def last_successful_flag_poll(self) -> Optional[datetime]:
        """
        Get the UTC time of the last poll that confirmed the local flag
        definitions are current.

        It moves when a poll applies the definitions in a 200 response, and when a
        304 confirms the definitions already loaded. It does not move on network
        or API errors, quota limiting, a missing ``secret_key``, a stale response
        that was ignored, or definitions read from a
        ``flag_definition_cache_provider``, because none of those confirm the
        definitions are current. A value that stops moving means polling is
        failing and the client is evaluating the last definitions it loaded.

        Returns:
            The UTC datetime of that poll, or None before the first one.

        Category:
            Feature flags
        """
        return self._last_successful_flag_poll

    def _set_feature_flags(
        self, flags: List[Any], parsed_v2_definitions: Dict[str, _ParsedDefinition]
    ) -> None:
        """Install definitions with the config version 2 documents parsed from them."""
        # Built before anything is assigned, so a malformed flag leaves the loaded
        # definitions as they were.
        feature_flags_by_key = {
            flag["key"]: flag for flag in flags if flag.get("key") is not None
        }
        self._feature_flags = flags
        self.feature_flags_by_key = feature_flags_by_key
        self._parsed_v2_definitions = parsed_v2_definitions

    def get_feature_variants(
        self,
        distinct_id: ID_TYPES,
        groups: Optional[Mapping[str, Union[str, int]]] = None,
        person_properties: Optional[Dict[str, Any]] = None,
        group_properties: Optional[Dict[str, Dict[str, Any]]] = None,
        disable_geoip: Optional[bool] = None,
        flag_keys_to_evaluate: Optional[list[str]] = None,
        device_id: Optional[str] = None,
        *,
        person_property_keys_known_absent: Optional[Iterable[str]] = None,
        group_property_keys_known_absent: Optional[Mapping[str, Iterable[str]]] = None,
    ) -> dict[str, Union[bool, str]]:
        """
        Get feature flag variants for a user.

        Args:
            distinct_id: The distinct ID of the user.
            groups: A dictionary of group information.
            person_properties: A dictionary of person properties.
            group_properties: A dictionary of group properties.
            disable_geoip: Whether to disable GeoIP for this request.
            flag_keys_to_evaluate: A list of specific flag keys to evaluate. If provided,
                only these flags will be evaluated, improving performance.
            device_id: The device ID for this request.
            person_property_keys_known_absent: Person property keys known to be absent.
                See ``evaluate_flags``.
            group_property_keys_known_absent: Group property keys known to be absent,
                keyed by group type. See ``evaluate_flags``.

        Category:
            Feature flags
        """
        resp_data = self.get_flags_decision(
            distinct_id,
            groups,
            person_properties,
            group_properties,
            disable_geoip,
            flag_keys_to_evaluate,
            device_id=device_id,
            person_property_keys_known_absent=person_property_keys_known_absent,
            group_property_keys_known_absent=group_property_keys_known_absent,
        )
        return to_values(resp_data) or {}

    def get_feature_payloads(
        self,
        distinct_id: ID_TYPES,
        groups: Optional[Mapping[str, Union[str, int]]] = None,
        person_properties: Optional[Dict[str, Any]] = None,
        group_properties: Optional[Dict[str, Dict[str, Any]]] = None,
        disable_geoip: Optional[bool] = None,
        flag_keys_to_evaluate: Optional[list[str]] = None,
        device_id: Optional[str] = None,
        *,
        person_property_keys_known_absent: Optional[Iterable[str]] = None,
        group_property_keys_known_absent: Optional[Mapping[str, Iterable[str]]] = None,
    ) -> dict[str, Optional[str]]:
        """
        Get feature flag payloads for a user, preserving valid serialized JSON.

        Args:
            distinct_id: The distinct ID of the user.
            groups: A dictionary of group information.
            person_properties: A dictionary of person properties.
            group_properties: A dictionary of group properties.
            disable_geoip: Whether to disable GeoIP for this request.
            flag_keys_to_evaluate: A list of specific flag keys to evaluate. If provided,
                only these flags will be evaluated, improving performance.
            device_id: The device ID for this request.
            person_property_keys_known_absent: Person property keys known to be absent.
                See ``evaluate_flags``.
            group_property_keys_known_absent: Group property keys known to be absent,
                keyed by group type. See ``evaluate_flags``.

        Examples:
            ```python
            payloads = posthog.get_feature_payloads('<distinct_id>')
            ```

        Category:
            Feature flags
        """
        resp_data = self.get_flags_decision(
            distinct_id,
            groups,
            person_properties,
            group_properties,
            disable_geoip,
            flag_keys_to_evaluate,
            device_id=device_id,
            person_property_keys_known_absent=person_property_keys_known_absent,
            group_property_keys_known_absent=group_property_keys_known_absent,
        )
        return {
            key: _parse_flag_payload(payload, decode=False)
            for key, payload in (to_payloads(resp_data) or {}).items()
        }

    def get_feature_flags_and_payloads(
        self,
        distinct_id: ID_TYPES,
        groups: Optional[Mapping[str, Union[str, int]]] = None,
        person_properties: Optional[Dict[str, Any]] = None,
        group_properties: Optional[Dict[str, Dict[str, Any]]] = None,
        disable_geoip: Optional[bool] = None,
        flag_keys_to_evaluate: Optional[list[str]] = None,
        device_id: Optional[str] = None,
        *,
        person_property_keys_known_absent: Optional[Iterable[str]] = None,
        group_property_keys_known_absent: Optional[Mapping[str, Iterable[str]]] = None,
    ) -> FlagsAndPayloads:
        """
        Get feature flags and payloads for a user.

        Args:
            distinct_id: The distinct ID of the user.
            groups: A dictionary of group information.
            person_properties: A dictionary of person properties.
            group_properties: A dictionary of group properties.
            disable_geoip: Whether to disable GeoIP for this request.
            flag_keys_to_evaluate: A list of specific flag keys to evaluate. If provided,
                only these flags will be evaluated, improving performance.
            device_id: The device ID for this request.
            person_property_keys_known_absent: Person property keys known to be absent.
                See ``evaluate_flags``.
            group_property_keys_known_absent: Group property keys known to be absent,
                keyed by group type. See ``evaluate_flags``.

        Examples:
            ```python
            result = posthog.get_feature_flags_and_payloads('<distinct_id>')
            ```

        Category:
            Feature flags
        """
        resp = self.get_flags_decision(
            distinct_id,
            groups,
            person_properties,
            group_properties,
            disable_geoip,
            flag_keys_to_evaluate,
            device_id=device_id,
            person_property_keys_known_absent=person_property_keys_known_absent,
            group_property_keys_known_absent=group_property_keys_known_absent,
        )
        response = to_flags_and_payloads(resp)
        payloads = response.get("featureFlagPayloads")
        if payloads is not None:
            response["featureFlagPayloads"] = {
                key: _parse_flag_payload(payload, decode=False)
                for key, payload in payloads.items()
            }
        return response

    def get_flags_decision(
        self,
        distinct_id: Optional[ID_TYPES] = None,
        groups: Optional[Mapping[str, Union[str, int]]] = None,
        person_properties: Optional[Dict[str, Any]] = None,
        group_properties: Optional[Dict[str, Dict[str, Any]]] = None,
        disable_geoip: Optional[bool] = None,
        flag_keys_to_evaluate: Optional[list[str]] = None,
        device_id: Optional[str] = None,
        *,
        person_property_keys_known_absent: Optional[Iterable[str]] = None,
        group_property_keys_known_absent: Optional[Mapping[str, Iterable[str]]] = None,
    ) -> FlagsResponse:
        """
        Get feature flags decision.

        Args:
            distinct_id: The distinct ID of the user.
            groups: A dictionary of group information.
            person_properties: A dictionary of person properties.
            group_properties: A dictionary of group properties.
            disable_geoip: Whether to disable GeoIP for this request.
            flag_keys_to_evaluate: A list of specific flag keys to evaluate. If provided,
                only these flags will be evaluated, improving performance.
            device_id: The device ID for this request.
            person_property_keys_known_absent: Person property keys known to be absent.
                See ``evaluate_flags``.
            group_property_keys_known_absent: Group property keys known to be absent,
                keyed by group type. See ``evaluate_flags``.

        Examples:
            ```python
            decision = posthog.get_flags_decision('user123')
            ```

        Category:
            Feature flags
        """
        person_keys_known_absent, group_keys_known_absent = _validate_known_absent_keys(
            person_property_keys_known_absent, group_property_keys_known_absent
        )
        try:
            return self._get_flags_decision(
                distinct_id,
                groups,
                person_properties,
                group_properties,
                disable_geoip,
                flag_keys_to_evaluate,
                device_id=device_id,
                person_property_keys_known_absent=person_keys_known_absent,
                group_property_keys_known_absent=group_keys_known_absent,
            )
        except Exception as err:
            self.log.exception("Unable to get feature flags: %s", err)
            return normalize_flags_response({})

    def _get_flags_decision(
        self,
        distinct_id: Optional[ID_TYPES] = None,
        groups: Optional[Mapping[str, Union[str, int]]] = None,
        person_properties: Optional[Dict[str, Any]] = None,
        group_properties: Optional[Dict[str, Dict[str, Any]]] = None,
        disable_geoip: Optional[bool] = None,
        flag_keys_to_evaluate: Optional[list[str]] = None,
        device_id: Optional[str] = None,
        *,
        person_property_keys_known_absent: Optional[Iterable[str]] = None,
        group_property_keys_known_absent: Optional[Mapping[str, Iterable[str]]] = None,
    ) -> FlagsResponse:
        if self.disabled or _disabled_by_module(self):
            return normalize_flags_response({})

        groups = groups or {}
        person_properties = person_properties or {}
        group_properties = group_properties or {}

        if distinct_id is None:
            distinct_id = get_context_distinct_id()

        if device_id is None:
            device_id = get_context_device_id()

        if disable_geoip is None:
            disable_geoip = self.disable_geoip

        if not groups:
            groups = {}

        request_data: Dict[str, Any] = {
            "distinct_id": distinct_id,
            "groups": groups,
            "person_properties": person_properties,
            "group_properties": group_properties,
            "geoip_disable": disable_geoip,
            "device_id": device_id,
        }

        if flag_keys_to_evaluate:
            request_data["flag_keys_to_evaluate"] = flag_keys_to_evaluate

        person_keys_known_absent, group_keys_known_absent = _validate_known_absent_keys(
            person_property_keys_known_absent, group_property_keys_known_absent
        )
        if person_keys_known_absent:
            request_data["person_property_keys_known_absent"] = person_keys_known_absent
        if group_keys_known_absent:
            request_data["group_property_keys_known_absent"] = group_keys_known_absent

        resp_data = flags(
            self.api_key,
            self.host,
            timeout=self.feature_flags_request_timeout_seconds,
            max_retries=self.feature_flags_request_max_retries,
            **request_data,
        )

        if not self._logged_untyped_flags_response and _has_untyped_flag_records(
            resp_data
        ):
            self._logged_untyped_flags_response = True
            self.log.info(_UNTYPED_FLAGS_RESPONSE_MESSAGE)
        response = normalize_flags_response(resp_data)
        # Server-controlled gate for minimal $feature_flag_called events. Only the
        # v2 response shape carries it; absent (legacy shape, older server, team
        # not gated) means False.
        self._minimal_flag_called_events = (
            response.get("minimalFlagCalledEvents") is True
        )
        return response

    @no_throw()
    def capture(
        self, event: str, **kwargs: Unpack[OptionalCaptureArgs]
    ) -> Optional[str]:
        """
        Captures an event manually. [Learn about capture best practices](https://posthog.com/docs/product-analytics/capture-events)

        Set special properties and identity behavior with their dedicated methods or options:

        - **User identity.** Pass ``distinct_id`` on this call, or call ``identify_context()`` inside ``new_context()`` to tag every event in the block.
        - **Person properties.** Call ``set()`` or ``set_once()``, or pass ``$set`` and ``$set_once`` inside ``properties``.
        - **Groups.** Pass ``groups={"company": "company_id"}`` to link the event to a group, and call ``group_identify()`` to set properties on that group.
        - **Personless events.** Omit ``distinct_id`` outside an identified context, or pass ``options={"process_person_profile": False}`` when supplying a ``distinct_id``.

        Args:
            event: The event name to capture.
            distinct_id: The distinct ID of the user.
            properties: A dictionary of properties to include with the event.
            timestamp: The timestamp of the event. UTC is preferred; non-UTC
                datetimes and parseable ISO timestamp strings are converted to UTC.
            uuid: A unique identifier for the event. If provided, it must be a
                valid UUID string or uuid.UUID instance; invalid values are
                ignored and replaced with a newly generated UUID.
            groups: A dictionary of group information. It merges into a
                ``$groups`` property and wins key by key.
            flags: A FeatureFlagEvaluations snapshot from evaluate_flags(). The
                exact values from the snapshot are attached with no extra /flags
                request.
            send_feature_flags: Deprecated. Prefer flags=... from
                evaluate_flags(). When truthy, evaluates flags during capture and
                attaches them to the event.
            disable_geoip: Whether to disable GeoIP for this event. It wins
                over a ``$geoip_disable`` in context tags or
                ``super_properties``. A ``$geoip_disable`` property in this
                call's ``properties`` wins over it.
            options: Capture options for this event, such as
                ``{"process_person_profile": False}``. Sent as given, for
                PostHog to validate. They override context options and
                ``super_options``, which fill in before ``before_send`` runs.
                An option overrides its legacy ``$`` property, such as
                ``$process_person_profile``. A ``None`` option counts as unset.
                An identify-style event, such as ``$identify`` or ``$set``,
                gets ``process_person_profile: True`` when this call leaves it
                unset, unless the SDK generated its distinct ID.

        Examples:
            ```python
            # Anonymous event
            posthog.capture('some-anon-event')
            posthog.capture('background-job', distinct_id='user_123', options={'process_person_profile': False})
            ```
            ```python
            # Context usage
            from posthog import identify_context, new_context
            with new_context():
                identify_context('distinct_id_of_the_user')
                posthog.capture('user_signed_up')
                posthog.capture('user_logged_in')
                posthog.capture('some-custom-action', distinct_id='distinct_id_of_the_user')
            ```
            ```python
            # Set event properties
            posthog.capture(
                "user_signed_up",
                distinct_id="distinct_id_of_the_user",
                properties={
                    "login_type": "email",
                    "is_free_trial": "true",
                    "$set": {"name": "Max Hedgehog"}
                }
            )
            ```
            ```python
            # Page view event
            posthog.capture('$pageview', distinct_id="distinct_id_of_the_user", properties={'$current_url': 'https://example.com'})
            ```

        Category:
            Capture
        """
        return self._capture(event, self._analytics_lane, **kwargs)

    @no_throw()
    def capture_ai(
        self, event: str, **kwargs: Unpack[OptionalCaptureArgs]
    ) -> Optional[str]:
        """Capture an AI event on the dedicated AI capture endpoint.

        Beta: the signature is stable; operational limits (per-event size
        cap, batching, endpoint) may change without notice.

        Use the ``posthog.ai`` wrappers for OpenAI, Anthropic, Gemini, LangChain,
        and OpenTelemetry rather than building ``$ai_*`` payloads by hand.

        Takes the same arguments and returns the same value as `capture()`:
        the event UUID, or None when the event was not admitted (disabled
        client, dropped by `ai_trace_sample_rate`, or dropped by `before_send`).
        The event is queued on an isolated AI lane with its own consumer pool and a higher per-event
        size cap, posting to the dedicated AI ingestion endpoint. The payload
        is sent as given, with one exception: an event over
        the AI event limit (see `capture_ai_max_event_bytes`) is sent without
        `$ai_input`, `$ai_output`, `$ai_output_choices`, `$ai_input_state`,
        `$ai_output_state` and `$ai_tools`, and with
        `$ai_content_removal_reason="event_too_large"` and
        `$ai_event_bytes_before_removal` added. It is dropped with an error
        log if it is still too large. An event PostHog refuses as too large
        is resent once the same way.

        Category:
            Capture
        """
        if isinstance(event, str) and not event.startswith("$ai_"):
            self.log.debug(
                "capture_ai called with non-AI event name %r; routing it to the AI endpoint anyway.",
                event,
            )
        return self._capture(event, self._ai_lane, **kwargs)

    def _capture(
        self, event: str, lane: _Lane, **kwargs: Unpack[OptionalCaptureArgs]
    ) -> Optional[str]:
        """Shared message-building body of `capture()` and `capture_ai()`; `lane` picks the wire destination."""
        distinct_id = kwargs.get("distinct_id", None)
        properties = kwargs.get("properties", None)
        timestamp = kwargs.get("timestamp", None)
        uuid = kwargs.get("uuid", None)
        groups = kwargs.get("groups", None)
        flags_snapshot = kwargs.get("flags", None)
        send_feature_flags = kwargs.get("send_feature_flags", False)
        disable_geoip = kwargs.get("disable_geoip", None)
        options = _event_options(kwargs.get("options", None))
        # Internal, set for minimal $feature_flag_called events: a strict allowlist
        # applied to the fully-enriched properties dict just before enqueueing.
        property_allowlist = kwargs.get("_property_allowlist", None)
        pinned_properties = kwargs.get("_pinned_properties", None)
        before_send_drops = kwargs.get("_before_send_drops", None)

        properties = dict(properties or {})

        trace_properties = (
            _get_current_otel_span_properties()
            if self.capture_trace_context or kwargs.get("_capture_trace_context")
            else None
        )

        properties = _add_context_session_id(properties)

        (distinct_id, personless) = get_identity_state(distinct_id)

        msg = {
            "properties": properties,
            "timestamp": timestamp,
            "distinct_id": distinct_id,
            "event": event,
            "uuid": uuid,
            "options": options,
        }

        if groups:
            _merge_groups(properties, groups)

        context_properties = _context_tag_defaults()
        # Sample before send_feature_flags so a dropped trace makes no flag request.
        if not _sample_ai_trace_event(
            msg,
            self.ai_trace_sample_rate,
            self.log,
            _EventDefaults(
                property_layers=(context_properties, self.super_properties or {})
            ),
        ):
            return None

        extra_properties: dict[str, Any] = {}

        # Precedence: an explicit ``flags`` snapshot always wins, regardless of
        # ``send_feature_flags``. The snapshot guarantees the event carries the same
        # values the developer branched on with no additional network call. The
        # ``send_feature_flags`` path only runs when no snapshot is provided.
        if flags_snapshot is not None:
            if send_feature_flags:
                self.log.warning(
                    "[FEATURE FLAGS] Both `flags` and `send_feature_flags` were passed to "
                    "capture(); using `flags` and ignoring `send_feature_flags`."
                )
            extra_properties = flags_snapshot._get_event_properties()
        else:
            feature_variants: Optional[dict[str, Union[bool, str]]] = {}

            # Parse and normalize send_feature_flags parameter
            flag_options = self._parse_send_feature_flags(send_feature_flags)

            if flag_options["should_send"]:
                warnings.warn(
                    "`send_feature_flags` is deprecated and will be removed in a future major "
                    "version. Pass a `flags` snapshot from `posthog.evaluate_flags(...)` instead "
                    "— it avoids a second `/flags` request per capture and guarantees the event "
                    "carries the exact flag values your code branched on.",
                    DeprecationWarning,
                    stacklevel=2,
                )
                try:
                    if flag_options["only_evaluate_locally"] is True:
                        # Local evaluation explicitly requested
                        feature_variants = self.get_all_flags(
                            distinct_id,
                            groups=(groups or {}),
                            person_properties=flag_options["person_properties"],
                            group_properties=flag_options["group_properties"],
                            disable_geoip=disable_geoip,
                            only_evaluate_locally=True,
                            flag_keys_to_evaluate=flag_options["flag_keys_filter"],
                            person_property_keys_known_absent=flag_options.get(
                                "person_property_keys_known_absent"
                            ),
                            group_property_keys_known_absent=flag_options.get(
                                "group_property_keys_known_absent"
                            ),
                        )
                    elif flag_options["only_evaluate_locally"] is False:
                        # Remote evaluation explicitly requested
                        feature_variants = self.get_feature_variants(
                            distinct_id,
                            groups,
                            person_properties=flag_options["person_properties"],
                            group_properties=flag_options["group_properties"],
                            disable_geoip=disable_geoip,
                            flag_keys_to_evaluate=flag_options["flag_keys_filter"],
                            person_property_keys_known_absent=flag_options.get(
                                "person_property_keys_known_absent"
                            ),
                            group_property_keys_known_absent=flag_options.get(
                                "group_property_keys_known_absent"
                            ),
                        )
                    elif self.feature_flags:
                        # Local flags available, prefer local evaluation
                        feature_variants = self.get_all_flags(
                            distinct_id,
                            groups=(groups or {}),
                            person_properties=flag_options["person_properties"],
                            group_properties=flag_options["group_properties"],
                            disable_geoip=disable_geoip,
                            only_evaluate_locally=True,
                            flag_keys_to_evaluate=flag_options["flag_keys_filter"],
                            person_property_keys_known_absent=flag_options.get(
                                "person_property_keys_known_absent"
                            ),
                            group_property_keys_known_absent=flag_options.get(
                                "group_property_keys_known_absent"
                            ),
                        )
                    else:
                        # Fall back to remote evaluation
                        feature_variants = self.get_feature_variants(
                            distinct_id,
                            groups,
                            person_properties=flag_options["person_properties"],
                            group_properties=flag_options["group_properties"],
                            disable_geoip=disable_geoip,
                            flag_keys_to_evaluate=flag_options["flag_keys_filter"],
                            person_property_keys_known_absent=flag_options.get(
                                "person_property_keys_known_absent"
                            ),
                            group_property_keys_known_absent=flag_options.get(
                                "group_property_keys_known_absent"
                            ),
                        )
                except Exception as e:
                    self.log.exception(
                        f"[FEATURE FLAGS] Unable to get feature variants: {e}"
                    )

            for feature, variant in (feature_variants or {}).items():
                extra_properties[f"$feature/{feature}"] = variant

            active_feature_flags = [
                key
                for (key, value) in (feature_variants or {}).items()
                if value is not False
            ]
            if active_feature_flags:
                extra_properties["$active_feature_flags"] = active_feature_flags

        return self._enqueue(
            msg,
            disable_geoip,
            lane,
            property_allowlist=property_allowlist,
            context_properties=context_properties,
            context_options=_context_get_context_options(),
            personless=personless,
            system_properties=system_context(),
            flag_properties=extra_properties,
            trace_properties=trace_properties,
            pinned_properties=pinned_properties,
            before_send_drops=before_send_drops,
        )

    def _parse_send_feature_flags(self, send_feature_flags) -> SendFeatureFlagsOptions:
        """
        Parse and normalize send_feature_flags parameter into a standard format.

        Args:
            send_feature_flags: Either bool or SendFeatureFlagsOptions dict

        Returns:
            SendFeatureFlagsOptions: Normalized options with keys: should_send, only_evaluate_locally,
                  person_properties, group_properties, flag_keys_filter

        Raises:
            TypeError: If send_feature_flags is not bool or dict
        """
        if isinstance(send_feature_flags, dict):
            options: SendFeatureFlagsOptions = {
                "should_send": True,
                "only_evaluate_locally": send_feature_flags.get(
                    "only_evaluate_locally"
                ),
                "person_properties": send_feature_flags.get("person_properties"),
                "group_properties": send_feature_flags.get("group_properties"),
                "flag_keys_filter": send_feature_flags.get("flag_keys_filter"),
            }
            # Validate here so invalid keys fail the whole capture call instead of
            # being swallowed as a flag enrichment failure.
            person_keys_known_absent, group_keys_known_absent = (
                _validate_known_absent_keys(
                    send_feature_flags.get("person_property_keys_known_absent"),
                    send_feature_flags.get("group_property_keys_known_absent"),
                )
            )
            if person_keys_known_absent:
                options["person_property_keys_known_absent"] = person_keys_known_absent
            if group_keys_known_absent:
                options["group_property_keys_known_absent"] = group_keys_known_absent
            return options
        elif isinstance(send_feature_flags, bool):
            return {
                "should_send": send_feature_flags,
                "only_evaluate_locally": None,
                "person_properties": None,
                "group_properties": None,
                "flag_keys_filter": None,
            }
        else:
            raise TypeError(
                f"Invalid type for send_feature_flags: {type(send_feature_flags)}. "
                f"Expected bool or dict."
            )

    @no_throw()
    def set(self, **kwargs: Unpack[OptionalSetArgs]) -> Optional[str]:
        """
        Set properties on a person profile.

        Uses ``identify_context()`` when ``distinct_id`` is omitted, and folds
        active context tags into ``$set``. Without a distinct ID (explicit or
        from ``identify_context()``), the call sends nothing and returns ``None``.

        Args:
            distinct_id: The distinct ID of the user.
            properties: A dictionary of properties to set.
            timestamp: The timestamp of the event. UTC is preferred; non-UTC
                datetimes and parseable ISO timestamp strings are converted to UTC.
            uuid: A unique identifier for the event. If provided, it must be a
                valid UUID string or uuid.UUID instance; invalid values are
                ignored and replaced with a newly generated UUID.
            disable_geoip: Whether to disable GeoIP for this event.
            options: Capture options for this event, sent as given.
                ``process_person_profile`` defaults to ``True``.

        Examples:
            ```python
            # Set with distinct id
            posthog.set(distinct_id='user123', properties={'name': 'Max Hedgehog'})
            ```

        Category:
            Identification

        Note: Errors are logged rather than raised unless ``debug=True``.
        """
        distinct_id = kwargs.get("distinct_id", None)
        properties = kwargs.get("properties", None)
        timestamp = kwargs.get("timestamp", None)
        uuid = kwargs.get("uuid", None)
        disable_geoip = kwargs.get("disable_geoip", None)

        properties = properties or {}

        properties = add_context_tags(properties)

        (distinct_id, personless) = get_identity_state(distinct_id)

        if personless or not properties:
            return None  # Personless set() does nothing

        msg = {
            "timestamp": timestamp,
            "distinct_id": distinct_id,
            "$set": properties,
            "event": "$set",
            "uuid": uuid,
            "options": _event_options(kwargs.get("options", None)),
        }

        return self._enqueue(
            msg, disable_geoip, context_options=_context_get_context_options()
        )

    @no_throw()
    def set_once(self, **kwargs: Unpack[OptionalSetArgs]) -> Optional[str]:
        """
        Set properties on a person profile only if they haven't been set before.

        Follows the same context ``distinct_id`` and tag rules as ``set()``, without
        overwriting existing person properties.

        Args:
            distinct_id: The distinct ID of the user.
            properties: A dictionary of properties to set once.
            timestamp: The timestamp of the event. UTC is preferred; non-UTC
                datetimes and parseable ISO timestamp strings are converted to UTC.
            uuid: A unique identifier for the event. If provided, it must be a
                valid UUID string or uuid.UUID instance; invalid values are
                ignored and replaced with a newly generated UUID.
            disable_geoip: Whether to disable GeoIP for this event.
            options: Capture options for this event, sent as given.
                ``process_person_profile`` defaults to ``True``.

        Examples:
            ```python
            posthog.set_once(distinct_id='user123', properties={'initial_signup_date': '2024-01-01'})
            ```

        Category:
            Identification

        Note: Errors are logged rather than raised unless ``debug=True``.
        """
        distinct_id = kwargs.get("distinct_id", None)
        properties = kwargs.get("properties", None)
        timestamp = kwargs.get("timestamp", None)
        uuid = kwargs.get("uuid", None)
        disable_geoip = kwargs.get("disable_geoip", None)
        properties = properties or {}

        properties = add_context_tags(properties)

        (distinct_id, personless) = get_identity_state(distinct_id)

        if personless or not properties:
            return None  # Personless set_once() does nothing

        msg = {
            "timestamp": timestamp,
            "distinct_id": distinct_id,
            "$set_once": properties,
            "event": "$set_once",
            "uuid": uuid,
            "options": _event_options(kwargs.get("options", None)),
        }

        return self._enqueue(
            msg, disable_geoip, context_options=_context_get_context_options()
        )

    @no_throw()
    def group_identify(
        self,
        group_type: str,
        group_key: str,
        properties: Optional[Dict[str, Any]] = None,
        timestamp: Optional[Union[datetime, str]] = None,
        uuid: Optional[Union[str, UUID]] = None,
        disable_geoip: Optional[bool] = None,
        distinct_id: Optional[ID_TYPES] = None,
        options: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """
        Identify a group and set its properties.

        Requires the Group Analytics add-on. Pass ``name`` in ``properties`` to set
        the group's display name in PostHog, and pass ``groups={group_type: group_key}``
        on ``capture()`` to link events to the group.

        Args:
            group_type: The type of group (e.g., 'company', 'team'). Required -
                the call is dropped with a warning if it is missing or empty.
            group_key: The unique identifier for the group. Required - the call
                is dropped with a warning if it is missing or empty.
            properties: A dictionary of properties to set on the group.
            timestamp: The timestamp of the event. UTC is preferred; non-UTC
                datetimes and parseable ISO timestamp strings are converted to UTC.
            uuid: A unique identifier for the event. If provided, it must be a
                valid UUID string or uuid.UUID instance; invalid values are
                ignored and replaced with a newly generated UUID.
            disable_geoip: Whether to disable GeoIP for this event.
            distinct_id: The distinct ID of the user performing the action.
                Falls back to the context distinct ID, then to
                ``$<group_type>_<group_key>``.
            options: Capture options for this event, sent as given.
                ``process_person_profile`` is ``True`` unless this call sets it.

        Examples:
            ```python
            posthog.group_identify('company', 'company_id_in_your_db', {
                'name': 'Awesome Inc.',
                'employees': 11
            })
            ```

        Category:
            Identification

        Note: Errors are logged rather than raised unless ``debug=True``.
        """
        if not stringify_id(group_type):
            self.log.warning(
                "group_identify() called without a group_type, dropping the $groupidentify event"
            )
            return None

        if not stringify_id(group_key):
            self.log.warning(
                "group_identify() called without a group_key, dropping the $groupidentify event"
            )
            return None

        properties = properties or {}

        distinct_id = _group_identify_distinct_id(distinct_id, group_type, group_key)

        msg: Dict[str, Any] = {
            "event": "$groupidentify",
            "properties": {
                "$group_type": group_type,
                "$group_key": group_key,
                "$group_set": properties,
            },
            "distinct_id": distinct_id,
            "timestamp": timestamp,
            "uuid": uuid,
            "options": _event_options(options),
        }

        # No context session: this event's distinct id is not the session's
        # user, and a session takes the person of its latest event.
        return self._enqueue(
            msg,
            disable_geoip,
            context_properties=_context_tag_defaults(),
            context_options=_context_get_context_options(),
        )

    @no_throw()
    def alias(
        self,
        previous_id: ID_TYPES,
        distinct_id: Optional[str],
        timestamp: Optional[Union[datetime, str]] = None,
        uuid: Optional[str] = None,
        disable_geoip: Optional[bool] = None,
        options: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """
        Create an alias between two distinct IDs.

        Never alias users to a shared placeholder ID such as ``"anonymous"``.

        Args:
            previous_id: The previous distinct ID. Required - the call is dropped
                with a warning if it is missing or empty.
            distinct_id: The new distinct ID to alias to. Required - the call is
                dropped with a warning if it is missing or empty. The context
                distinct ID is never used here.
            timestamp: The timestamp of the event. UTC is preferred; non-UTC
                datetimes and parseable ISO timestamp strings are converted to UTC.
            uuid: A unique identifier for the event. If provided, it must be a
                valid UUID string or uuid.UUID instance; invalid values are
                ignored and replaced with a newly generated UUID.
            disable_geoip: Whether to disable GeoIP for this event.
            options: Capture options for this event, sent as given.
                ``process_person_profile`` is ``True`` unless this call sets it.

        Examples:
            ```python
            posthog.alias(previous_id='distinct_id', distinct_id='alias_id')
            ```

        Category:
            Identification

        Note: Errors are logged rather than raised unless ``debug=True``.
        """
        previous_id = stringify_id(previous_id)
        if not previous_id:
            self.log.warning(
                "alias() called without a previous_id, dropping the $create_alias event"
            )
            return None

        # The alias target always comes from the caller: a context id can come
        # from a client-controlled request header.
        distinct_id = _explicit_distinct_id(distinct_id)
        if not distinct_id:
            self.log.warning(
                "alias() called without a distinct_id, dropping the $create_alias event"
            )
            return None

        msg: Dict[str, Any] = {
            "properties": {
                "distinct_id": previous_id,
                "alias": distinct_id,
            },
            "timestamp": timestamp,
            "event": "$create_alias",
            "distinct_id": previous_id,
            "uuid": uuid,
            "options": _event_options(options),
        }

        if get_context_session_id():
            msg["properties"]["$session_id"] = str(get_context_session_id())

        return self._enqueue(
            msg,
            disable_geoip,
            context_properties=_context_tag_defaults(),
            context_options=_context_get_context_options(),
        )

    def capture_exception(
        self,
        exception: Optional[ExceptionArg],
        *,
        level: Optional[str] = None,
        **kwargs: Unpack[OptionalCaptureArgs],
    ) -> Optional[str]:
        """
        Capture an exception for error tracking. Never raises, even when ``debug=True``.

        Duplicate calls on the same exception instance send only one event.

        Contexts only autocapture uncaught exceptions escaping ``new_context()``, so
        call ``capture_exception()`` manually when catching and handling an error
        gracefully. Passing ``None`` reads ``sys.exc_info()``.

        Returns the event UUID, or ``None`` if skipped or dropped.

        When OpenTelemetry is installed and a valid span is active, its trace and
        span IDs are added as ``$trace_id`` and ``$span_id`` event properties,
        unless the event, a context tag or ``super_properties`` sets either one.

        Args:
            exception: The exception to capture, or ``None`` to read ``sys.exc_info()``.
            level: The ``$exception_level``, such as ``"warning"`` or ``"fatal"``.
                Defaults to ``"error"``. An unknown value counts as unset.
            distinct_id: The distinct ID of the user.
            properties: A dictionary of additional properties. Reserved exception
                properties, such as ``$exception_list`` and ``$exception_level``,
                are ignored.
            flags: A ``FeatureFlagEvaluations`` snapshot from ``evaluate_flags()``.
                Attaches those exact flag values to the captured `$exception` event.
            send_feature_flags: Deprecated. Pass ``flags`` from ``evaluate_flags()`` instead.
            disable_geoip: Whether to disable GeoIP for this event.

        Examples:
            ```python
            try:
                # Some code that might fail
                pass
            except Exception as e:
                posthog.capture_exception(e, distinct_id='user_distinct_id', properties=additional_properties)
            ```

        Category:
            Error Tracking
        """
        distinct_id = kwargs.get("distinct_id", None)
        properties = kwargs.get("properties", None)
        flags_snapshot = kwargs.get("flags", None)
        send_feature_flags = kwargs.get("send_feature_flags", False)
        disable_geoip = kwargs.get("disable_geoip", None)
        # this function shouldn't ever throw an error, so it logs exceptions instead of raising them.
        # this is important to ensure we don't unexpectedly re-raise exceptions in the user's code.
        try:
            properties = properties or {}

            # Check if this exception has already been captured
            if exception is not None and exception_is_already_captured(exception):
                self.log.debug("Exception already captured, skipping")
                return None

            if exception is not None:
                exc_info = exc_info_from_error(exception)
            else:
                exc_info = sys.exc_info()

            if exc_info is None or exc_info == (None, None, None):
                self.log.warning("No exception information available")
                return None

            if exception is None and exception_is_already_captured(exc_info):
                self.log.debug("Exception already captured, skipping")
                return None

            # Format stack trace for cymbal
            capture_metadata_input = dict(kwargs).get("_capture_metadata")
            capture_metadata = (
                capture_metadata_input
                if isinstance(capture_metadata_input, dict)
                else {}
            )
            mechanism = capture_metadata.get("mechanism")
            all_exceptions_with_trace = exceptions_from_error_tuple(
                exc_info, mechanism=mechanism if isinstance(mechanism, dict) else None
            )

            # Add in-app property to frames in the exceptions
            event = handle_in_app(
                {
                    "exception": {
                        "values": all_exceptions_with_trace,
                    },
                },
                in_app_include=self.in_app_modules,
                project_root=self.project_root,
            )
            all_exceptions_with_trace_and_in_app = event["exception"]["values"]

            caller_properties = properties
            properties = {
                "$exception_list": all_exceptions_with_trace_and_in_app,
                "$exception_level": _exception_level(
                    capture_metadata.get("level"), level
                ),
            }
            source = capture_metadata.get("source")
            if isinstance(source, str) and source:
                properties["$exception_source"] = source
            properties.update(_without_reserved_exception_properties(caller_properties))

            context_enabled = get_capture_exception_code_variables_context()
            context_mask = get_code_variables_mask_patterns_context()
            context_ignore = get_code_variables_ignore_patterns_context()
            context_mask_url_credentials = (
                get_code_variables_mask_url_credentials_context()
            )
            context_detect_secrets = get_code_variables_detect_secrets_context()

            enabled = (
                context_enabled
                if context_enabled is not None
                else self.capture_exception_code_variables
            )
            mask_patterns = (
                context_mask
                if context_mask is not None
                else self.code_variables_mask_patterns
            )
            ignore_patterns = (
                context_ignore
                if context_ignore is not None
                else self.code_variables_ignore_patterns
            )
            mask_url_credentials = (
                context_mask_url_credentials
                if context_mask_url_credentials is not None
                else self.code_variables_mask_url_credentials
            )
            detect_secrets = (
                context_detect_secrets
                if context_detect_secrets is not None
                else self.code_variables_detect_secrets
            )

            if enabled:
                try_attach_code_variables_to_frames(
                    all_exceptions_with_trace_and_in_app,
                    exc_info,
                    mask_patterns=mask_patterns,
                    ignore_patterns=ignore_patterns,
                    mask_url_credentials=mask_url_credentials,
                    detect_secrets=detect_secrets,
                )

            if self.log_captured_exceptions:
                self.log.exception(exception, extra=kwargs)

            timestamp = kwargs.get("timestamp", None)
            uuid = kwargs.get("uuid", None)
            groups = kwargs.get("groups", None)
            res = self.capture(
                "$exception",
                distinct_id=distinct_id,
                properties=properties,
                timestamp=timestamp,
                uuid=uuid,
                groups=groups,
                flags=flags_snapshot,
                send_feature_flags=send_feature_flags,
                disable_geoip=disable_geoip,
                options=kwargs.get("options", None),
                _capture_trace_context=True,
            )

            # Mark the exception as captured to prevent duplicate captures,
            # including one taken from sys.exc_info()
            if res is not None:
                mark_exception_as_captured(exc_info, res)

            return res
        except Exception as e:
            self.log.exception(f"Failed to capture exception: {e}")
            return None

    @classmethod
    def _reinit_client_registry_after_fork(cls):
        """Replace the inherited registry lock once in each forked child."""
        child_pid = os.getpid()
        if cls._client_registry_pid == child_pid:
            return

        # The lock may have been held by a parent thread at fork time. Replace it
        # without acquiring it, while preserving inherited active-client records.
        cls._client_registry_lock = threading.Lock()
        cls._client_registry_pid = child_pid

    @staticmethod
    def _reinit_after_fork_weak(weak_self):
        """
        Reinitialize the client after a fork.
        Garbage collected if the client is deleted.
        """
        Client._reinit_client_registry_after_fork()

        self = weak_self()
        if self is None:
            return
        self._reinit_after_fork()

    def _reinit_after_fork(self):
        """Reinitialize fork-unsafe client state in a forked child process.

        Registered via os.register_at_fork(after_in_child=...) so it runs
        exactly once in each child, before any user code, covering all code
        paths (capture, flush, join, etc.).

        Python threads do not survive fork(), so each lane's queue and
        consumer pool are rebuilt (see `_Lane.rebuild_after_fork`).
        """
        terminal_requested = (
            self._join_requested or self._shutdown_requested or self._workers_joined
        )
        for lane in self._lanes:
            lane.rebuild_after_fork(closed=terminal_requested)

        self._lifecycle_lock = threading.Lock()
        self._lifecycle_condition = threading.Condition(self._lifecycle_lock)
        self._lifecycle_owner = None
        # The parent's email session and its lock are not safe to share with the child.
        self._emails = None
        self._deferred_lifecycle_thread_pending = False
        self._deferred_lifecycle_dirty = False
        self._lifecycle_callback_context = ContextVar(
            "posthog_lifecycle_callback", default=False
        )
        self._skip_metrics_autocapture_flush = ContextVar(
            "posthog_skip_metrics_autocapture_flush", default=False
        )
        self._deferred_flush_lock = threading.Lock()
        self._deferred_flush_pending = False
        self._deferred_flush_followup = False
        self._deferred_flush_followup_timeout = None
        self._deferred_flush_followup_metrics = False

        # Async runner threads do not survive fork(); recreate lazily on next async cache call.
        self._flag_definition_cache_provider_async_runner = None
        self._flag_definition_cache_provider_async_runner_lock = threading.Lock()
        # A call the parent gave up on does not run in the child.
        self._flag_definition_cache_provider_sync_runner = _BlockingCallRunner()
        if self._workload_tokens is not None:
            self._workload_tokens._reinit_after_fork()

        # A parent thread may have been publishing or caching flag definitions at
        # fork time.
        self._flag_definition_publication_lock = threading.RLock()
        self._flag_definition_cache_write_lock = threading.RLock()
        self._definition_load_retry_lock = threading.Lock()
        self._definition_load_finished = threading.Condition(
            self._definition_load_retry_lock
        )
        self._definition_loads_in_flight = 0
        self._definition_loading_thread_ids = []

        # Metrics locks may have been held by a parent thread at fork time; replace
        # them (never acquire them) so the child can't deadlock on a vanished holder.
        self._metrics_lock = threading.Lock()
        if self._metrics is not None:
            self._metrics._reinit_after_fork()
        self._traces_lock = threading.Lock()
        # A fresh variable: an inherited handle resets the old one on exit,
        # which would restore the parent process's outer span.
        self._active_span_var = ContextVar("posthog_active_span", default=None)
        if self._traces is not None:
            self._traces.reinit_after_fork(self._active_span_var)

        # Unknown definitions cannot establish shared provenance in a new worker.
        if self._flag_definition_fingerprint.startswith("remote-only:"):
            self._flag_definition_fingerprint = f"remote-only:{uuid4().hex}"
            self.flag_definition_version += 1

        # If using Redis cache, we must reinitialize to get a fresh connection (fork-safe).
        # If using Memory cache, we keep it as-is to benefit from the inherited warm cache.
        if isinstance(self.flag_cache, RedisFlagCache):
            self.flag_cache = self._initialize_flag_cache(self.flag_fallback_cache_url)
        if self.flag_cache:
            self.flag_cache._write_lock = threading.Lock()
            self.flag_cache._advance_generation(
                self.flag_definition_version, self._flag_definition_fingerprint
            )

        reset_sessions()

        # Start child threads only after replacing every lock they can touch.
        if terminal_requested:
            self.poller = None
        elif self.enable_local_evaluation and self.poll_interval:
            self.poller = Poller(
                interval=timedelta(seconds=self.poll_interval),
                execute=self._load_feature_flags,
            )
            self.poller.start()
        else:
            self.poller = None

    def _normalize_poll_interval(self, poll_interval):
        # type: (Optional[float]) -> Optional[float]
        """Return the polling interval to use; ``0`` or ``None`` disables polling."""
        if poll_interval is None:
            return None
        if (
            isinstance(poll_interval, bool)
            or not isinstance(poll_interval, (int, float))
            or (isinstance(poll_interval, float) and math.isnan(poll_interval))
        ):
            self.log.warning(
                "[FEATURE FLAGS] poll_interval %r is not a number; using the default of %s seconds.",
                poll_interval,
                _DEFAULT_POLL_INTERVAL_SECONDS,
            )
            return _DEFAULT_POLL_INTERVAL_SECONDS
        if poll_interval == 0:
            return poll_interval
        if poll_interval > _MAX_POLL_INTERVAL_SECONDS:
            self.log.warning(
                "[FEATURE FLAGS] poll_interval %s is above the maximum; lowered to %s seconds.",
                poll_interval,
                _MAX_POLL_INTERVAL_SECONDS,
            )
            return _MAX_POLL_INTERVAL_SECONDS
        if poll_interval < _MIN_POLL_INTERVAL_SECONDS:
            self.log.warning(
                "[FEATURE FLAGS] poll_interval %s is below the minimum; raised to %s seconds.",
                poll_interval,
                _MIN_POLL_INTERVAL_SECONDS,
            )
            return _MIN_POLL_INTERVAL_SECONDS
        return poll_interval

    def _normalize_event_uuid(self, msg):
        # type: (...) -> None
        """Ensure `msg["uuid"]` is a valid uuid string, generating one if missing or invalid."""
        # Always send a uuid, so we can always return one
        msg["uuid"] = _resolve_event_uuid(msg.pop("uuid", None))

    def _report_capture_failure(
        self, error: Exception, batch: list[dict], endpoint: str
    ) -> None:
        """Hand a failed sync-mode send to `on_error`, like the queued path does.

        Without a handler, or when the failed capture ran inside `on_error`,
        log one aggregate line instead, so the loss stays visible without recursion.
        """
        if not self.on_error or getattr(_on_error_state, "active", False):
            self.log.error(_capture_loss_message(error, len(batch), endpoint))
            return
        _on_error_state.active = True
        try:
            self.on_error(error, batch)
        except Exception as callback_error:
            self.log.error("on_error handler failed: %s", callback_error)
        finally:
            _on_error_state.active = False

    def _enqueue(
        self,
        msg,
        disable_geoip,
        lane=None,
        property_allowlist=None,
        context_properties=None,
        context_options=None,
        personless=False,
        system_properties=None,
        flag_properties=None,
        trace_properties=None,
        pinned_properties=None,
        before_send_drops=None,
    ):
        # type: (...) -> Optional[str]
        """Push a new `msg` onto a lane's queue (analytics when unspecified), return the event uuid or None."""

        if lane is None:
            lane = self._analytics_lane

        if self.disabled or _disabled_by_module(self):
            return None

        timestamp = msg["timestamp"]
        if timestamp is None:
            timestamp = datetime.now(tz=timezone.utc)

        # add common
        try:
            msg["timestamp"] = _normalize_timestamp(timestamp)
        except ValueError:
            self.log.warning(
                "Invalid timestamp; it must be a datetime or an ISO 8601 string. "
                "Falling back to the current UTC time."
            )
            msg["timestamp"] = _rfc3339_timestamp(datetime.now(tz=timezone.utc))

        self._normalize_event_uuid(msg)

        if not msg.get("properties"):
            msg["properties"] = {}

        msg["options"] = msg.get("options") or {}

        _fill_event_defaults(
            msg,
            _build_event_defaults(
                super_properties=self.super_properties,
                super_options=self.super_options,
                release_id=self._release_id,
                context_properties=context_properties,
                context_options=context_options,
                personless=personless,
                property_allowlist=property_allowlist,
                is_server=self.is_server,
                disable_geoip=self.disable_geoip,
                call_disable_geoip=disable_geoip,
                system_properties=system_properties,
                flag_properties=flag_properties,
                trace_properties=trace_properties,
                library_id=self._library_id,
                library_version=self._library_version,
                pinned_properties=pinned_properties,
            ),
        )

        # Applied after every enrichment step (system context, $lib/$lib_version,
        # filled defaults), so the final event shape is exactly the allowlist
        # regardless of where a property came from.
        if property_allowlist is not None:
            msg["properties"] = {
                k: v for k, v in msg["properties"].items() if k in property_allowlist
            }

        msg["distinct_id"] = stringify_id(msg.get("distinct_id", None))

        msg = clean(msg)

        # Read once, because the module-level callback can change in another thread.
        before_send = self.before_send
        if before_send is not None:
            event_name = msg.get("event")
            try:
                modified_msg = before_send(msg)
                if modified_msg is None:
                    self.log.debug("Event dropped by before_send callback")
                    if before_send_drops is not None:
                        before_send_drops.append(msg["event"])
                    return None
                if not isinstance(modified_msg, dict):
                    _log_before_send_bad_return(self.log, event_name, modified_msg)
                    return None
                msg = clean(modified_msg)
            except Exception as e:
                _log_before_send_error(self.log, event_name, e)
                return None

        # Re-normalized after before_send, which may have replaced or removed
        # msg["uuid"], so the returned uuid always matches the wire event.
        self._normalize_event_uuid(msg)
        sent_uuid = msg["uuid"]

        if _drop_unsendable_event(self.log, msg):
            return None

        self.log.debug("queueing %s on the %s lane", msg["event"], lane.name)

        # if send is False, return msg as if it was successfully queued, unless
        # shutdown has already closed this lane's admission.
        if not self.send:
            if lane.run_sync_if_open(lambda: None):
                return sent_uuid
            self.log.warning(
                "%s lane received event %s after shutdown, dropping it",
                lane.name,
                msg["event"],
            )
            return None

        if self.sync_mode:
            self.log.debug("enqueued with blocking %s.", msg["event"])

            ai_event = lane.endpoint == _CAPTURE_AI_V1_PATH
            try:
                capped_size = (
                    serialized_properties_size(msg)
                    if ai_event
                    else len(
                        json.dumps(
                            msg, cls=_DatetimeSerializer, allow_nan=False
                        ).encode()
                    )
                )
            except Exception:
                self.log.error("Unable to serialize event for sizing, dropping.")
                return None
            max_msg_size = lane.size_limit.limit()
            if ai_event and capped_size > max_msg_size:
                fitted = fit_ai_event(msg, capped_size, max_msg_size, self.log)
                if fitted is not None:
                    msg, capped_size = fitted
            if capped_size > max_msg_size:
                # Log only name and size: AI events may carry unredacted
                # multimodal payloads that must not leak into logs.
                self.log.error(
                    "Event %s (%d bytes) exceeds the %d byte limit for %s, dropping.",
                    msg["event"],
                    capped_size,
                    max_msg_size,
                    lane.endpoint,
                )
                return None

            def send_sync() -> None:
                # Sync mode bypasses the lane's queue but keeps its wire config,
                # so AI events still post to the AI endpoint.
                _send_v1_batch(
                    self.api_key,
                    self.host,
                    [msg],
                    compression=lane.capture_compression,
                    timeout=lane.timeout,
                    max_retries=self.max_retries,
                    historical_migration=self.historical_migration,
                    sdk_info=self._sdk_info,
                    path=lane.endpoint,
                    event_limit=lane.size_limit,
                )

            try:
                admitted = lane.run_sync_if_open(send_sync)
            except Exception as e:
                self._report_capture_failure(e, [msg], lane.endpoint)
                if self.debug:
                    raise
                return None
            if admitted:
                return sent_uuid
            self.log.warning(
                "%s lane received event %s after shutdown, dropping it",
                lane.name,
                msg["event"],
            )
            return None

        if lane.enqueue(msg):
            self.log.debug("enqueued %s.", msg["event"])
            return sent_uuid

        if not lane.available:
            self.log.warning(
                "%s lane is unavailable because a compatible queue could not be "
                "initialized, dropping event %s",
                lane.name,
                msg["event"],
            )
        elif lane._closed:
            self.log.warning(
                "%s lane received event %s after shutdown, dropping it",
                lane.name,
                msg["event"],
            )
        else:
            self.log.warning(
                "%s lane queue is full (maxsize %d), dropping event %s",
                lane.name,
                lane.queue.maxsize,
                msg["event"],
            )
        return None

    @property
    def metrics(self) -> PostHogMetrics:
        """
        The `posthog.metrics` API: a statsd-style pre-aggregating metrics client — alpha.

        Samples fold into per-series aggregates in memory and flush as one OTLP
        data point per series per window, so recording from hot paths is cheap.
        Configure via the ``metrics`` client option; pending metrics flush on
        ``shutdown()``.

        Examples:
            ```python
            client = Posthog("<ph_project_api_key>", metrics={"service_name": "billing-worker"})
            client.metrics.count("invoices.processed", 1, attributes={"plan": "pro"})
            client.metrics.gauge("queue.depth", 42)
            client.metrics.histogram("job.duration", 187, unit="ms")
            ```
        """
        if self._metrics is None:
            with self._metrics_lock:
                if self._metrics is None:
                    # Same no-throw semantics as the rest of the public client surface:
                    # a bad metrics config degrades to defaults instead of raising from
                    # the first chained metrics.count() call (raise only in debug mode).
                    try:
                        self._metrics = PostHogMetrics(self, self._metrics_config)
                    except Exception as e:
                        if self.debug:
                            raise e
                        self.log.exception(
                            f"Error initializing metrics, using default configuration: {e}"
                        )
                        self._metrics = PostHogMetrics(self, None)
        return self._metrics

    @property
    def _traces_pipeline(self) -> Optional[PostHogTraces]:
        if (
            self._traces_config is None
            or self._traces_config is False
            or self._shutdown_requested
        ):
            return self._traces
        if self._traces is None:
            with self._traces_lock:
                # Re-checked under the lock, which shutdown takes before it
                # reads the pipeline, so neither can miss the other.
                if self._traces is None and not self._shutdown_requested:
                    try:
                        config = resolve_traces_config(
                            self._traces_config, host_resource_attributes()
                        )
                        drops = DropLog(config.flush_interval)
                        self._traces = PostHogTraces(
                            self,
                            config,
                            self._tracing_context,
                            self._active_span_var,
                            SpanExporter(self, config, drops),
                            drops,
                        )
                        # Sync mode has no exit hook for events; spans still
                        # queue for the timer, so they need their own.
                        if self.sync_mode and self.send:
                            atexit.register(self._atexit_spans)
                    except Exception:
                        # Off rather than defaults: defaults would drop a
                        # before_span_send hook and export unscrubbed spans.
                        self.log.exception("Error initializing traces; tracing is off")
                        self._traces_config = False
        return self._traces

    def _tracing_context(self) -> Dict[str, Optional[str]]:
        # The request context's identity, which the Django middleware fills
        # from the X-POSTHOG-* headers: the span's person/session join keys.
        return _get_active_span_context()

    def start_span(
        self,
        name: str,
        *,
        kind: Optional[str] = None,
        attributes: Optional[Mapping[str, Any]] = None,
        parent: Union[Span, str, None] = None,
        tracestate: Optional[str] = None,
        start_time: Union[datetime, float, None] = None,
    ) -> Span:
        """
        Start a span for distributed tracing. Alpha.

        The span API is experimental and can change in a minor release. Spans
        already sent are kept; the SDK API isn't frozen yet.

        Returns a span handle. Use it as a context manager to make it the active
        span for the block and end it on exit (recording a raised exception on
        the way out); or call ``end()`` yourself for a span that cannot wrap a
        block. Spans started inside the block nest under it automatically.
        Always returns a usable handle, even when tracing is off, so calling
        code never branches. At ``max_live_spans`` open spans, the SDK first
        evicts spans open longer than ``max_span_age`` seconds, which are never
        exported. If it is still at the limit, the returned span isn't recorded.

        Args:
            name: A low-cardinality operation name, e.g. ``GET /users/:id``.
                Variable values belong in attributes, not the name.
            kind: ``internal`` (default), ``server``, ``client``, ``producer``
                or ``consumer``.
            attributes: Initial attributes.
            parent: A span handle, or an inbound W3C ``traceparent`` header
                value to continue a remote trace. Defaults to the active span.
                A forked child starts with no active span; pass the parent
                span to continue a trace across a fork. The active span is
                tracked with ``contextvars``, so it carries across ``await``.
                Threads don't reliably inherit it, so pass ``parent=span`` in
                a thread or a ``ThreadPoolExecutor`` task. A malformed
                ``traceparent`` starts a new trace and doesn't raise. A
                continued trace propagates the sampled flag it received.
                PostHog doesn't sample, so the span is exported whichever way
                the flag is set.
            tracestate: The inbound ``tracestate`` header accompanying a
                ``traceparent`` string ``parent``; preserved and propagated.
            start_time: A ``datetime`` or epoch seconds, to backdate the span.
                PostHog clamps a start time more than 24 hours old to the
                receive time.

        Examples:
            ```python
            posthog = Posthog("<ph_project_api_key>", traces={"service_name": "checkout-api"})

            with posthog.start_span("POST /checkout", parent=request.headers.get("traceparent")) as span:
                span.set_attribute("plan", user.plan)
                with posthog.start_span("db.query", kind="client"):
                    ...
                outgoing_headers = {"traceparent": span.traceparent()}
            ```

        Category:
            Tracing
        """
        pipeline = self._traces_pipeline
        if pipeline is None:
            return _inert_span(parent, tracestate, self._active_span_var)
        return pipeline.start_span(
            name,
            kind=kind,
            attributes=attributes,
            parent=parent,
            tracestate=tracestate,
            start_time=start_time,
        )

    def get_active_span(self) -> Optional[Span]:
        """
        The span that is active in the current context, or ``None``. Alpha.

        Only entering a span (``with posthog.start_span(...) as span:``) makes
        it active; a span started manually is not. Use it to propagate the
        trace to the next service: ``span.traceparent()`` is the header value.

        Examples:
            ```python
            span = posthog.get_active_span()
            if span is not None:
                headers["traceparent"] = span.traceparent()
            ```

        Category:
            Tracing
        """
        return self._active_span_var.get()

    def flush(self, timeout_seconds: Optional[float] = 10) -> None:
        """
        Attempt immediate delivery of queued events, ended spans and autocaptured metrics, keeping the client reusable.

        For a client shared across requests or serverless invocations (including
        the module-level client), call ``flush()`` before a short-lived invocation
        returns. Use ``shutdown()`` instead only for final process cleanup or when
        disposing of a client that will not be reused. Flush does not stop the
        background workers or feature flag poller, and does not end open spans.

        Returning does not guarantee server receipt: pending work can remain after
        a timeout or span export failure, and failed events may be dropped by the
        consumers. Calls made directly from SDK callbacks such as ``on_error`` are
        deferred rather than blocking the worker that invoked the callback.

        Args:
            timeout_seconds: Seconds to wait for event queues to drain, shared
                across event lanes. Defaults to 10 seconds. Pass ``None`` to wait
                without a time limit; this does not guarantee successful delivery.
                Queued spans flush concurrently. The span exporter waits up to
                this many seconds for an in-flight flush, then uses a fresh drain
                budget once it acquires the lock. If the lock wait times out, the
                in-flight flush is left to finish. At least one span request is
                attempted after acquiring the lock, even with no budget left;
                retriable failures are retried after backoff while budget remains,
                with one last attempt at the deadline. Each span request is
                bounded by the client's ``timeout`` in
                seconds, and the last request is not cut short. This is therefore
                not a strict wall-clock limit for the whole call. With ``None``,
                a retriable span failure is left for a later flush rather than
                retried within this call.

        Examples:
            ```python
            posthog.capture('event_name', distinct_id='user_id')
            # Before a serverless invocation returns; keep the shared client open.
            posthog.flush(timeout_seconds=10)
            ```
        """
        include_metrics_autocapture = not self._skip_metrics_autocapture_flush.get()
        if self._defer_flush_from_callback(
            timeout_seconds, include_metrics_autocapture
        ):
            return
        try:
            # Spans drain with events: serverless handlers call flush(), not
            # shutdown(), and leaving spans on their own timer would lose them.
            span_flush = self._start_span_flush(timeout_seconds)
            # Autocaptured metrics would otherwise wait for their export timer.
            metrics_flush = (
                self._start_metrics_autocapture_flush()
                if include_metrics_autocapture
                else None
            )
            deadline: Optional[float] = None
            with self._drain_lanes_together():
                if timeout_seconds is None:
                    for lane in self._lanes:
                        lane.flush(None)
                else:
                    deadline = time.monotonic() + timeout_seconds
                    for lane in self._lanes:
                        lane.flush(max(0.0, deadline - time.monotonic()))
            if metrics_flush is not None:
                metrics_flush(
                    None if deadline is None else max(0.0, deadline - time.monotonic())
                )
            if span_flush is not None:
                # The last span request is bounded only by the request
                # timeout, so the wait is not.
                span_flush(None)
        except Exception as e:
            self.log.exception("error flushing queue: %s", e)
            return

    def _start_metrics_autocapture_flush(
        self,
    ) -> Optional[Callable[[Optional[float]], None]]:
        autocapture = self._metrics_autocapture
        return autocapture.start_flush() if autocapture is not None else None

    def _start_span_flush(
        self, timeout_seconds: Optional[float]
    ) -> Optional[Callable[[Optional[float]], None]]:
        """Flush spans alongside the events, so a handler waits one round trip, not two.

        Returns a waiter taking the seconds to wait, or ``None`` when nothing
        is queued. When no thread can start (interpreter shutdown), the waiter
        runs the flush on the calling thread, after the caller has flushed the
        event lanes.
        """
        traces = self._traces
        if traces is None or not traces.has_queued_spans():
            return None

        def flush_spans() -> None:
            try:
                traces.flush(timeout_seconds)
            except Exception as e:
                self.log.exception("error flushing spans: %s", e)

        flusher = threading.Thread(
            target=flush_spans, name="posthog-span-flush", daemon=True
        )
        try:
            flusher.start()
        except RuntimeError:
            return lambda _seconds: flush_spans()
        return flusher.join

    def _is_consumer_thread(self) -> bool:
        current = threading.current_thread()
        return any(current in lane.consumers for lane in self._lanes)

    def _is_lifecycle_callback_thread(self) -> bool:
        if self._lifecycle_callback_context.get():
            return True
        current = threading.current_thread()
        if self._is_consumer_thread() or current is self.poller:
            return True
        runner = self._flag_definition_cache_provider_async_runner
        return runner is not None and runner.owns_thread(current)

    def _start_lifecycle_thread(self, target, name: str, *args) -> None:
        threading.Thread(
            target=target,
            args=args,
            name=f"posthog-{name}",
            daemon=True,
        ).start()

    def _defer_lifecycle_from_callback(self) -> bool:
        if not self._is_lifecycle_callback_thread():
            return False
        with self._lifecycle_lock:
            self._deferred_lifecycle_dirty = True
            if self._deferred_lifecycle_thread_pending:
                return True
            self._deferred_lifecycle_thread_pending = True

        def run() -> None:
            while True:
                with self._lifecycle_lock:
                    self._deferred_lifecycle_dirty = False
                    require_shutdown = self._shutdown_requested
                operation = "shutdown" if require_shutdown else "join"
                try:
                    self._run_lifecycle(require_shutdown=require_shutdown)
                except BaseException:
                    self.log.exception("Deferred %s failed", operation)

                with self._lifecycle_lock:
                    if self._deferred_lifecycle_dirty:
                        continue
                    self._deferred_lifecycle_thread_pending = False
                    return

        self._start_lifecycle_thread(run, "lifecycle")
        return True

    def _defer_flush_from_callback(
        self, timeout_seconds: Optional[float], include_metrics_autocapture: bool = True
    ) -> bool:
        if not self._is_lifecycle_callback_thread():
            return False
        with self._deferred_flush_lock:
            if self._deferred_flush_pending:
                if not self._deferred_flush_followup:
                    self._deferred_flush_followup = True
                    self._deferred_flush_followup_timeout = timeout_seconds
                    self._deferred_flush_followup_metrics = include_metrics_autocapture
                    return True
                self._deferred_flush_followup_metrics = (
                    self._deferred_flush_followup_metrics or include_metrics_autocapture
                )
                if (
                    self._deferred_flush_followup_timeout is not None
                    and timeout_seconds is not None
                ):
                    self._deferred_flush_followup_timeout = max(
                        self._deferred_flush_followup_timeout, timeout_seconds
                    )
                else:
                    self._deferred_flush_followup_timeout = None
                return True
            self._deferred_flush_pending = True

        def run() -> None:
            next_timeout = timeout_seconds
            next_metrics = include_metrics_autocapture
            while True:
                skip_token = self._skip_metrics_autocapture_flush.set(not next_metrics)
                try:
                    self.flush(next_timeout)
                finally:
                    self._skip_metrics_autocapture_flush.reset(skip_token)
                with self._deferred_flush_lock:
                    if self._deferred_flush_followup:
                        next_timeout = self._deferred_flush_followup_timeout
                        next_metrics = self._deferred_flush_followup_metrics
                        self._deferred_flush_followup = False
                        self._deferred_flush_followup_timeout = None
                        self._deferred_flush_followup_metrics = False
                        continue
                    self._deferred_flush_pending = False
                    return

        self._start_lifecycle_thread(run, "flush")
        return True

    def _run_lifecycle_cleanup(
        self,
        log_message: str,
        cleanup: Callable[[], None],
        errors: list[Exception],
    ) -> None:
        """Attempt one cleanup step without preventing later independent steps."""
        try:
            cleanup()
        except Exception as error:
            self.log.exception(log_message)
            errors.append(error)

    @contextmanager
    def _drain_lanes_together(self):
        """Signal every lane to drain before waiting on any of them.

        Lanes then drain in parallel under one budget. Otherwise a lane keeps
        batching on its normal cadence while the client waits on the lane before it.
        """
        signals: list[_DrainSignal] = []
        try:
            for lane in self._lanes:
                signal = lane._drain_signal
                signal.request()
                signals.append(signal)
            yield
        finally:
            for signal in signals:
                signal.complete()

    def _flush_or_discard_queues(self, errors: list[Exception]) -> None:
        try:
            with self._drain_lanes_together():
                self._flush_or_discard_each_lane(errors)
            return
        except Exception as error:
            self.log.exception("Failed to signal lane drains during lifecycle cleanup")
            errors.append(error)
        # Each lane's flush signals its own drain, so lanes still drain one by one.
        self._flush_or_discard_each_lane(errors)

    def _flush_or_discard_each_lane(self, errors: list[Exception]) -> None:
        for lane in self._lanes:
            try:
                if any(consumer.is_alive() for consumer in lane.consumers):
                    lane.flush(timeout_seconds=None)
                else:
                    lane.discard_undrainable_queued_work()
            except Exception as error:
                self.log.exception(
                    "Failed to drain %s lane during lifecycle cleanup", lane.name
                )
                errors.append(error)

    def _join_once(
        self,
        errors: list[Exception],
        flush_queues: bool = True,
        *,
        lanes_prepared: bool = False,
    ) -> None:
        self._close_flag_definition_cache_provider_early()
        if not self._workers_joined:
            if not lanes_prepared:
                for lane in self._lanes:
                    self._run_lifecycle_cleanup(
                        f"Failed to close {lane.name} lane during lifecycle cleanup",
                        lane.close,
                        errors,
                    )
                for lane in self._lanes:
                    self._run_lifecycle_cleanup(
                        f"Failed waiting for {lane.name} synchronous sends during lifecycle cleanup",
                        lane.wait_for_sync_sends,
                        errors,
                    )
            if flush_queues:
                self._flush_or_discard_queues(errors)
            for lane in self._lanes:
                self._run_lifecycle_cleanup(
                    f"Failed to stop {lane.name} lane during lifecycle cleanup",
                    lane.join,
                    errors,
                )
            # Ordinary cleanup failures are logged by each step. Reaching here
            # means every worker cleanup step was attempted once.
            self._workers_joined = True

        if not self._join_cleanup_complete:
            if self._workload_tokens is not None:
                # Cancel a running exchange first, so stopping the poller does
                # not wait out the exchange timeout.
                self._run_lifecycle_cleanup(
                    "Failed to cancel the workload token exchange during lifecycle cleanup",
                    self._workload_tokens.close,
                    errors,
                )
            # While a provider call is running, stopping the poller and shutting
            # the provider down share one time limit, so a stuck provider can't
            # hold shutdown up repeatedly. An idle provider gets its own limit, so
            # a slow definitions fetch can't use it up.
            provider_deadline = (
                time.monotonic() + _FLAG_DEFINITION_CACHE_PROVIDER_TIMEOUT_SECONDS
            )
            provider_call_was_running = (
                self._flag_definition_cache_provider_call_running()
            )
            if self.poller:
                self._run_lifecycle_cleanup(
                    "Failed to stop feature flag poller during lifecycle cleanup",
                    lambda: self._stop_poller(provider_deadline),
                    errors,
                )

            self._run_lifecycle_cleanup(
                "Failed to shut down feature flag cache provider during lifecycle cleanup",
                lambda: self._shutdown_flag_definition_cache_provider(
                    provider_deadline if provider_call_was_running else None
                ),
                errors,
            )
            if self._emails is not None:
                self._run_lifecycle_cleanup(
                    "Failed to close the email transport during lifecycle cleanup",
                    self._emails.close,
                    errors,
                )
            self._run_lifecycle_cleanup(
                "Failed to unregister client during lifecycle cleanup",
                self._unregister_duplicate_client,
                errors,
            )
            self._join_cleanup_complete = True

    def _close_flag_definition_cache_provider_early(self) -> None:
        # Closed before the lanes flush, which can take a while, so a poll still
        # running can't start a provider call or a definitions fetch meanwhile.
        # _stop_poller() would close it later anyway.
        if (
            not self._join_cleanup_complete
            and self._flag_definition_cache_provider is not None
        ):
            self._flag_definition_cache_provider_closed = True

    def _shutdown_once(self, errors: list[Exception]) -> None:
        self._close_flag_definition_cache_provider_early()
        if not self._workers_joined:
            # Close every lane before draining any of them so no producer can be
            # admitted between a completed flush and consumer shutdown.
            for lane in self._lanes:
                self._run_lifecycle_cleanup(
                    f"Failed to close {lane.name} lane during shutdown",
                    lane.close,
                    errors,
                )
            for lane in self._lanes:
                self._run_lifecycle_cleanup(
                    f"Failed waiting for {lane.name} synchronous sends during shutdown",
                    lane.wait_for_sync_sends,
                    errors,
                )
            self._flush_or_discard_queues(errors)

        if self._metrics is not None:
            self._run_lifecycle_cleanup(
                "Failed to flush metrics on shutdown", self._metrics.flush, errors
            )
            self._run_lifecycle_cleanup(
                "Failed to reset metrics on shutdown", self._metrics.reset, errors
            )
        if self._metrics_autocapture is not None:
            # Exports the last window, then removes the instrumentation.
            self._run_lifecycle_cleanup(
                "Failed to shut down metrics autocapture",
                self._metrics_autocapture.shutdown,
                errors,
            )
            self._metrics_autocapture = None
            atexit.unregister(self._atexit_metrics_autocapture)
        with self._traces_lock:
            traces = self._traces
        if traces is not None:
            self._run_lifecycle_cleanup(
                "Failed to flush spans on shutdown",
                lambda: traces.flush(_TRACES_SHUTDOWN_FLUSH_SECONDS),
                errors,
            )
            self._run_lifecycle_cleanup(
                "Failed to close traces on shutdown", traces.close, errors
            )
            # The sync-mode exit drain, so a shut-down client is collectable.
            atexit.unregister(self._atexit_spans)
        self._join_once(errors, flush_queues=False, lanes_prepared=True)
        self._run_lifecycle_cleanup(
            "Failed to clear feature flag deduplication state on shutdown",
            self.distinct_ids_feature_flags_reported.clear,
            errors,
        )
        self._run_lifecycle_cleanup(
            "Failed to clear experiment exposure deduplication state on shutdown",
            self._experiment_exposures_reported.clear,
            errors,
        )

        if self.exception_capture:
            self._run_lifecycle_cleanup(
                "Failed to close exception capture on shutdown",
                self.exception_capture.close,
                errors,
            )
        # Ordinary cleanup failures are logged by each step. Reaching here
        # means every shutdown cleanup step was attempted once.
        self._shutdown_complete = True

    def _run_lifecycle(self, require_shutdown: bool = False) -> None:
        while True:
            with self._lifecycle_condition:
                if require_shutdown and self._shutdown_complete:
                    if self.debug and self._lifecycle_cleanup_failed:
                        raise RuntimeError("client lifecycle cleanup failed")
                    return
                if not require_shutdown and (
                    self._join_cleanup_complete or self._shutdown_complete
                ):
                    if self.debug and self._lifecycle_cleanup_failed:
                        raise RuntimeError("client lifecycle cleanup failed")
                    return
                if self._lifecycle_owner is not None:
                    if self._is_lifecycle_callback_thread() or (
                        threading.current_thread() is self._lifecycle_owner
                    ):
                        return
                    self._lifecycle_condition.wait()
                    continue
                self._lifecycle_owner = threading.current_thread()

            try:
                errors: list[Exception] = []
                while True:
                    with self._lifecycle_lock:
                        run_shutdown = self._shutdown_requested

                    if run_shutdown:
                        self._shutdown_once(errors)
                    else:
                        self._join_once(errors)

                    with self._lifecycle_condition:
                        if (
                            self._shutdown_requested
                            and not self._shutdown_complete
                            and not run_shutdown
                        ):
                            continue
                        if errors:
                            self._lifecycle_cleanup_failed = True
                            raise errors[0]
                        self._lifecycle_owner = None
                        self._lifecycle_condition.notify_all()
                        return
            except BaseException:
                with self._lifecycle_condition:
                    self._lifecycle_owner = None
                    self._lifecycle_condition.notify_all()
                raise

    @no_throw()
    def _atexit(self) -> None:
        """Make a bounded delivery attempt, then stop daemon workers."""
        with self._lifecycle_condition:
            # A daemon lifecycle worker already owns cleanup. Do not wait for it
            # at interpreter exit; the process must remain free to terminate.
            if self._lifecycle_owner is not None:
                return
            self._lifecycle_owner = threading.current_thread()

        try:
            try:
                for lane in self._lanes:
                    lane.close()

                deadline = _get_atexit_deadline()
                span_flush = self._start_span_flush(
                    max(0.0, deadline - time.monotonic())
                )
                metrics_flush = self._start_metrics_autocapture_flush()
                for lane in self._lanes:
                    lane.flush(max(0.0, deadline - time.monotonic()))
                if metrics_flush is not None:
                    metrics_flush(max(0.0, deadline - time.monotonic()))
                self._join_span_flush(span_flush, deadline)
            finally:
                # Consumers are daemon threads. Publish a non-draining stop to
                # every consumer, but do not join in-flight requests at exit.
                for lane in self._lanes:
                    for consumer in lane.consumers:
                        consumer.pause()
        finally:
            with self._lifecycle_condition:
                self._lifecycle_owner = None
                self._lifecycle_condition.notify_all()

    @no_throw()
    def _atexit_metrics_autocapture(self) -> None:
        waiter = self._start_metrics_autocapture_flush()
        if waiter is not None:
            waiter(max(0.0, _get_atexit_deadline() - time.monotonic()))

    @no_throw()
    def _atexit_spans(self) -> None:
        # The span timer is a daemon thread that dies at exit.
        deadline = _get_atexit_deadline()
        span_flush = self._start_span_flush(max(0.0, deadline - time.monotonic()))
        self._join_span_flush(span_flush, deadline)

    def _join_span_flush(
        self, waiter: Optional[Callable[[Optional[float]], None]], deadline: float
    ) -> None:
        if waiter is not None:
            waiter(max(0.0, deadline - time.monotonic()))
        if self._traces is not None:
            # Not close(): an app's own shutdown() hook may still run and send them.
            self._traces.warn_if_queued()

    @no_throw()
    def join(self) -> None:
        """
        Attempt to process queued events and end the consumer threads. Do not use directly, call `shutdown()` instead.

        Failed or undrainable events may be dropped and reported through logging
        or ``on_error``; returning does not guarantee server receipt. Lifecycle
        cleanup is attempted once, and cleanup failures are logged without retry.

        Examples:
            ```python
            posthog.join()
            ```
        """
        with self._lifecycle_lock:
            self._join_requested = True
        if self._defer_lifecycle_from_callback():
            return
        self._run_lifecycle()

    @no_throw()
    def shutdown(self) -> None:
        """
        Attempt final delivery and permanently shut down the client.

        Call this for final process cleanup or when disposing of a client that
        will not be reused. It closes capture lanes, stops background workers and
        the feature flag poller, and tears down integrations. Do not call it at the
        end of each request or serverless invocation when the client is shared;
        call ``flush()`` before returning instead. A shut-down client cannot be
        reused; create a new client if needed.

        Normally this method blocks until queued events have been attempted and
        cleanup finishes. Failed or undrainable events may be dropped and
        reported through logging or ``on_error``; returning does not guarantee
        server receipt. Event draining has no timeout. Queued spans get one final
        flush with up to 30 seconds waiting for an in-flight flush, then a fresh
        30-second drain budget; the last HTTP request is not cut short. Any spans
        it cannot send are discarded with a warning, as are spans still open.
        A script that exits without calling ``shutdown()`` gets only a brief
        best-effort span flush, so don't rely on it.
        Lifecycle cleanup is attempted once, and cleanup failures
        are logged without retry. When called directly from an SDK callback such as
        ``on_error``, shutdown is deferred to avoid blocking the worker that
        invoked the callback. If the callback must coordinate a blocking
        shutdown, have it signal an
        application-owned thread and return before that thread calls shutdown.
        Do not wait inside the callback for another thread or task that calls a
        lifecycle method.

        Examples:
            ```python
            posthog.shutdown()
            ```
        """
        with self._lifecycle_lock:
            if self._shutdown_complete:
                if self.debug and self._lifecycle_cleanup_failed:
                    raise RuntimeError("client lifecycle cleanup failed")
                return
            self._shutdown_requested = True
        if self._defer_lifecycle_from_callback():
            return
        self._run_lifecycle(require_shutdown=True)

    def _stop_poller(self, deadline: float) -> None:
        poller = self.poller
        if poller is None:
            return
        if self._flag_definition_cache_provider is None:
            poller.stop()
            return
        # Closed before stopping, so a poll still running can't start another
        # provider call or fetch definitions while shutdown waits for it.
        self._flag_definition_cache_provider_closed = True
        # A poll blocked in a provider call is abandoned after the call's limit,
        # so stop waiting for it then.
        poller.stopped.set()
        poller.join(max(0.0, deadline - time.monotonic()))

    def _call_flag_definition_cache_provider(
        self,
        method_name: str,
        *args: Any,
        wait_for_idle: bool = False,
        deadline: Optional[float] = None,
    ) -> Any:
        """Call a provider method and return its result, awaiting it when it is
        awaitable.

        Provider calls run one at a time: each method is called on the sync
        runner's worker thread, as it may block, and an awaitable it returns is
        awaited on the async runner while still holding the slot. Each call,
        including awaiting its result, gets
        ``_FLAG_DEFINITION_CACHE_PROVIDER_TIMEOUT_SECONDS`` in total and raises
        ``TimeoutError`` past that. While a call that timed out is still running,
        later calls raise ``TimeoutError`` at once, or with ``wait_for_idle`` once
        it outlasts their own limit. After shutdown, no call other than
        ``shutdown`` itself is started. ``deadline`` replaces the call's own limit.
        """
        if deadline is None:
            deadline = (
                time.monotonic() + _FLAG_DEFINITION_CACHE_PROVIDER_TIMEOUT_SECONDS
            )
        runner = self._flag_definition_cache_provider_sync_runner

        def check_open() -> None:
            if (
                self._flag_definition_cache_provider_closed
                and method_name != "shutdown"
            ):
                raise RuntimeError("the cache provider has been shut down")

        def check_no_abandoned_async_call(wait: float) -> None:
            # An async call that timed out may still be cancelling on the loop.
            async_runner = self._flag_definition_cache_provider_async_runner
            if async_runner is not None and not async_runner.wait_for_abandoned(wait):
                raise _AbandonedAsyncProviderCallRunning(
                    "an earlier async cache provider call is still running"
                )

        def admit() -> None:
            # Checked again when the call takes the slot, so a call queued behind
            # shutdown, or behind an async call that has since timed out, doesn't
            # run after it. This must not block, as the slot's lock is held.
            check_open()
            check_no_abandoned_async_call(0.0)

        check_open()
        token = self._lifecycle_callback_context.set(True)
        try:
            while True:
                if wait_for_idle:
                    # Waited for outside the slot, so other callers aren't held up.
                    check_no_abandoned_async_call(max(0.0, deadline - time.monotonic()))
                try:
                    # Every method, even one marked as a coroutine function, is
                    # called on the worker thread, since it may block before
                    # returning an awaitable. Awaiting the result keeps the slot
                    # and the callback context, in the same budget, so no other
                    # call or shutdown can get in.
                    return runner.run_then_held(
                        lambda: getattr(
                            self._flag_definition_cache_provider, method_name
                        )(*args),
                        lambda result, remaining: (
                            self._run_flag_definition_cache_provider_awaitable(
                                result, time.monotonic() + remaining
                            )
                            if inspect.isawaitable(result)
                            else result
                        ),
                        timeout=max(0.0, deadline - time.monotonic()),
                        wait_for_idle=wait_for_idle,
                        admit=admit,
                    )
                except _AbandonedAsyncProviderCallRunning:
                    # An async call timed out while this one was queued behind
                    # it: wait for its cancellation within this call's budget.
                    if not wait_for_idle or time.monotonic() >= deadline:
                        raise
        finally:
            self._lifecycle_callback_context.reset(token)

    def _run_flag_definition_cache_provider_awaitable(
        self, awaitable: Any, deadline: float
    ) -> Any:
        """Await a provider result on the async runner, raising ``TimeoutError``
        and cancelling it when it does not finish by ``deadline``."""
        if deadline - time.monotonic() <= 0:
            if inspect.iscoroutine(awaitable):
                awaitable.close()
            raise TimeoutError("no time left to await the cache provider result")
        if not self._flag_definition_cache_provider_async_runner_lock.acquire(
            timeout=max(0.0, deadline - time.monotonic())
        ):
            if inspect.iscoroutine(awaitable):
                awaitable.close()
            raise TimeoutError("the async cache provider runner is busy")
        try:
            if self._flag_definition_cache_provider_async_runner is None:
                self._flag_definition_cache_provider_async_runner = (
                    _BackgroundEventLoopRunner()
                )
            return self._flag_definition_cache_provider_async_runner.run(
                awaitable, timeout=max(0.0, deadline - time.monotonic())
            )
        finally:
            self._flag_definition_cache_provider_async_runner_lock.release()

    def _flag_definition_cache_provider_call_running(self) -> bool:
        """Whether a provider call holds the slot, or an async call that timed
        out is still being cancelled."""
        if self._flag_definition_cache_provider is None:
            return False
        if not self._flag_definition_cache_provider_sync_runner.wait_idle(0):
            return True
        async_runner = self._flag_definition_cache_provider_async_runner
        return async_runner is not None and not async_runner.wait_for_abandoned(0)

    def _shutdown_flag_definition_cache_provider(
        self, deadline: Optional[float] = None
    ):
        if self._flag_definition_cache_provider is None:
            return
        if deadline is None:
            deadline = (
                time.monotonic() + _FLAG_DEFINITION_CACHE_PROVIDER_TIMEOUT_SECONDS
            )

        # Set first, so a poll still running after shutdown stopped waiting for it
        # can't call the provider again or publish to it.
        self._flag_definition_cache_provider_closed = True
        deferred = False
        try:
            self._call_flag_definition_cache_provider(
                "shutdown", wait_for_idle=True, deadline=deadline
            )
        except (
            _EarlierCallRunning,
            _AbandonedAsyncProviderCallRunning,
            _CallExpiredBeforeStart,
        ):
            # An earlier call outlasted the wait, so shutdown() never started.
            self.log.warning(
                "[FEATURE FLAGS] Cache provider shutdown deferred until an earlier "
                "cache provider call ends"
            )
            self._defer_flag_definition_cache_provider_shutdown()
            deferred = True
        except Exception as e:
            self.log.error(f"[FEATURE FLAGS] Cache provider shutdown error: {e}")
        finally:
            if not deferred:
                self._close_flag_definition_cache_provider_runners(deadline)

    def _defer_flag_definition_cache_provider_shutdown(self) -> None:
        """Call the provider's shutdown() on a daemon thread once the call holding
        the provider has ended, then close the runners."""
        sync_runner = self._flag_definition_cache_provider_sync_runner

        def run() -> None:
            sync_runner.wait_idle()
            async_runner = self._flag_definition_cache_provider_async_runner
            if async_runner is not None:
                async_runner.wait_for_abandoned(None)
            deadline = (
                time.monotonic() + _FLAG_DEFINITION_CACHE_PROVIDER_TIMEOUT_SECONDS
            )
            try:
                self._call_flag_definition_cache_provider(
                    "shutdown", wait_for_idle=True, deadline=deadline
                )
            except Exception as e:
                self.log.error(f"[FEATURE FLAGS] Cache provider shutdown error: {e}")
            finally:
                self._close_flag_definition_cache_provider_runners(deadline)

        threading.Thread(
            target=run, name="posthog-flag-cache-provider-shutdown", daemon=True
        ).start()

    def _close_flag_definition_cache_provider_runners(self, deadline: float) -> None:
        self._flag_definition_cache_provider_sync_runner.close()
        with self._flag_definition_cache_provider_async_runner_lock:
            if self._flag_definition_cache_provider_async_runner:
                self._flag_definition_cache_provider_async_runner.close(
                    timeout=max(0.0, deadline - time.monotonic())
                )
                self._flag_definition_cache_provider_async_runner = None

    def _flag_definitions_for_cache(self) -> FlagDefinitionCacheData:
        """The loaded definitions as the external definition cache stores them."""
        v1_flags, v2_flags = _split_by_config_version(self.feature_flags or [])
        data: Dict[str, Any] = {
            "flags": v1_flags,
            "group_type_mapping": self.group_type_mapping or {},
            "cohorts": self.cohorts or {},
            "minimal_flag_called_events": self._minimal_flag_called_events,
            "property_matching_version": self._property_matching_version,
        }
        if v2_flags:
            # Left out without such flags, so the data stays as before for them.
            data[_V2_FLAGS_CACHE_FIELD] = v2_flags
        if self._project_timezone.name is not None:
            # Left out when the definitions had none, as the field is then unknown.
            data["timezone"] = self._project_timezone.name
        return cast(FlagDefinitionCacheData, data)

    @staticmethod
    def _hash_flag_definitions(data: FlagDefinitionCacheData) -> str:
        # Hash only evaluation inputs, not transport metadata such as the ETag.
        flags = data["flags"]
        if isinstance(flags, list):
            # In the order the definition cache stores them, so a client that loads
            # them from the cache gives the same hash.
            v1_flags, v2_flags = _split_by_config_version(flags)
            flags = [*v1_flags, *v2_flags]
        inputs: Dict[str, Any] = {
            "flags": flags,
            "cohorts": data["cohorts"],
            "group_type_mapping": data["group_type_mapping"],
            "property_matching_version": data.get("property_matching_version", 1),
        }
        timezone_name = _timezone_name(data)
        if timezone_name is not None:
            # Left out without one, so definitions without a timezone keep the hash
            # that older releases give them.
            inputs["timezone"] = timezone_name
        serialized = json.dumps(
            inputs,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )
        return _hashlib.sha256(serialized.encode("utf-8")).hexdigest()

    def _update_flag_state(
        self,
        data: FlagDefinitionCacheData,
        *,
        _fingerprint: Optional[str] = None,
        _parsed_v2_definitions: Optional[Dict[str, _ParsedDefinition]] = None,
        _project_timezone: Optional[_ProjectTimezone] = None,
        _from_cache: bool = False,
    ) -> Optional[str]:
        """Publish definitions and return the old cache identity for unlocked cleanup.

        The fingerprint, the parsed config version 2 documents and the project's
        timezone are prepared before taking the publication lock; a caller that
        already holds it passes all three."""
        fingerprint = _fingerprint or self._hash_flag_definitions(data)
        flags = data["flags"] or []
        if _parsed_v2_definitions is None:
            _parsed_v2_definitions = _parse_definitions(flags)
        if _project_timezone is None:
            _project_timezone = _read_project_timezone(data)
        group_type_mapping = data["group_type_mapping"]
        cohorts = data["cohorts"]
        property_matching_version = data.get("property_matching_version", 1)
        # Absent server-controlled metadata resets to its legacy default.
        minimal_flag_called_events = data.get("minimal_flag_called_events") is True
        with self._flag_definition_publication_lock:
            old_fingerprint = self._flag_definition_fingerprint
            self._set_feature_flags(flags, _parsed_v2_definitions)
            if _from_cache and fingerprint != old_fingerprint:
                # The ETag validates the definitions this client fetched. A 304 for it
                # would keep other definitions read from the cache, such as those
                # another release wrote, until the feed changes.
                self._flags_etag = None
            self._definitions_loaded = True
            self.group_type_mapping = group_type_mapping
            self.cohorts = cohorts
            self._property_matching_version = property_matching_version
            self._project_timezone = _project_timezone
            self._minimal_flag_called_events = minimal_flag_called_events

            if fingerprint != self._flag_definition_fingerprint:
                self._flag_definition_fingerprint = fingerprint
                if self.flag_cache:
                    self.flag_definition_version += 1
                    # No Redis I/O under this lock. The fingerprint remains valid
                    # across processes; the counter fences this process's writes.
                    self.flag_cache._advance_generation(
                        self.flag_definition_version, fingerprint
                    )
                return old_fingerprint
        return None

    def _warn_unresolvable_flags(self) -> None:
        """Log flags the published definitions can never resolve locally.

        Call it after publication, outside the publication lock: classifying every
        flag walks its cohorts, and log handlers can be slow."""
        with self._flag_definition_publication_lock:
            definitions_fingerprint = self._flag_definition_fingerprint
            if definitions_fingerprint == self._unresolvable_flags_fingerprint:
                return
            snapshot = self._local_evaluation_snapshot()

        unresolvable = self._classify_unresolvable_flags(snapshot)

        with self._flag_definition_publication_lock:
            # Newer definitions or another caller own the warning for this state.
            if (
                definitions_fingerprint != self._flag_definition_fingerprint
                or definitions_fingerprint == self._unresolvable_flags_fingerprint
            ):
                return
            self._unresolvable_flags_fingerprint = definitions_fingerprint
            new_keys_by_reason: Dict[UnresolvedFlagReason, List[str]] = {}
            for key, (reason, fingerprint) in unresolvable.items():
                if self._warned_unresolvable_flags.get(key) != fingerprint:
                    new_keys_by_reason.setdefault(reason, []).append(key)
            # Rebuilt from the current definitions, so a flag that is deleted or
            # becomes resolvable is forgotten and warns again if it later becomes
            # unresolvable.
            self._warned_unresolvable_flags = {
                key: fingerprint for key, (_, fingerprint) in unresolvable.items()
            }

        self._log_unresolvable_flags(new_keys_by_reason)

    @staticmethod
    def _classify_unresolvable_flags(
        snapshot: _LocalEvaluationSnapshot,
    ) -> Dict[str, Tuple[UnresolvedFlagReason, str]]:
        """Map each never-resolvable flag key to its reason and a fingerprint of its
        definition."""
        unresolvable: Dict[str, Tuple[UnresolvedFlagReason, str]] = {}
        for flag in snapshot["flags"]:
            try:
                if flag.get("evaluation_runtime") == "client":
                    continue
                key = flag["key"]
                if not _is_config_version_1(flag):
                    reason = _v2_unresolved_reason(
                        flag, snapshot["parsed_v2_definitions"]
                    )
                else:
                    reason = _get_definition_unresolved_reason(
                        flag,
                        snapshot["flags_by_key"],
                        snapshot["cohorts"],
                        snapshot["group_type_mapping"],
                    )
            except Exception:
                # Evaluation reports a definition this malformed when the flag is used.
                continue
            if reason is None:
                continue
            fingerprint = _hashlib.sha256(
                json.dumps([reason.value, flag], sort_keys=True, default=str).encode(
                    "utf-8"
                )
            ).hexdigest()
            unresolvable[str(key)] = (reason, fingerprint)
        return unresolvable

    def _log_unresolvable_flags(
        self, new_keys_by_reason: Dict[UnresolvedFlagReason, List[str]]
    ) -> None:
        experience_continuity_keys = new_keys_by_reason.get(
            UnresolvedFlagReason.EXPERIENCE_CONTINUITY
        )
        if experience_continuity_keys:
            self.log.warning(
                f"[FEATURE FLAGS] {len(experience_continuity_keys)} flag(s) have "
                "experience continuity enabled and can't be evaluated locally "
                f"(reason: {UnresolvedFlagReason.EXPERIENCE_CONTINUITY.value}): "
                f"{', '.join(experience_continuity_keys)}. Evaluating them makes a "
                "remote request, or leaves them unresolved with "
                "only_evaluate_locally=True. To evaluate them locally, disable "
                "experience continuity on these flags in PostHog."
            )
        unsupported_definition_keys = new_keys_by_reason.get(
            UnresolvedFlagReason.UNSUPPORTED_DEFINITION
        )
        if unsupported_definition_keys:
            self.log.warning(
                f"[FEATURE FLAGS] {len(unsupported_definition_keys)} flag(s) use "
                "something local evaluation doesn't support, such as a static "
                "cohort, an unknown operator or filter type, a malformed value, or a "
                "missing or circular flag dependency "
                f"(reason: {UnresolvedFlagReason.UNSUPPORTED_DEFINITION.value}): "
                f"{', '.join(unsupported_definition_keys)}. Evaluating them makes a "
                "remote request when evaluation reaches that part, or leaves them "
                "unresolved with only_evaluate_locally=True. To evaluate them "
                "locally, change these flags in PostHog or upgrade posthog."
            )

    def _local_evaluation_snapshot(self) -> _LocalEvaluationSnapshot:
        # Capture references together. Publication replaces these collections, so
        # recursive and multi-flag evaluations can finish on their original rules.
        with self._flag_definition_publication_lock:
            return {
                "flags": self.feature_flags or [],
                "flags_by_key": self.feature_flags_by_key or {},
                "group_type_mapping": self.group_type_mapping or {},
                "cohorts": self.cohorts or {},
                "property_matching_version": self._property_matching_version,
                "minimal_flag_called_events": self._minimal_flag_called_events,
                "flag_definition_version": self.flag_definition_version,
                "parsed_v2_definitions": self._parsed_v2_definitions,
                "project_timezone": self._project_timezone.zone,
            }

    def _flag_definition_cache_provider_is_closed(self) -> bool:
        # A method rather than the attribute, as shutdown can set it between
        # checks, which mypy would otherwise treat as unreachable.
        return self._flag_definition_cache_provider_closed

    def _load_feature_flags(self, *, wait_for_exchange: bool = True):
        if (
            self._flag_definition_cache_provider is not None
            and not self._has_local_evaluation_auth()
        ):
            # Without a key this client cannot fetch, so it only reads the cache.
            self._load_flag_definitions_from_cache_provider()
            return

        # Once shutdown closes the provider, a load quietly does nothing.
        if self._flag_definition_cache_provider_is_closed():
            return
        should_fetch = True
        if self._flag_definition_cache_provider is not None:
            try:
                should_fetch = self._call_flag_definition_cache_provider(
                    "should_fetch_flag_definitions"
                )
            except Exception as e:
                # A call that waited behind shutdown fails once the provider closes.
                if self._flag_definition_cache_provider_is_closed():
                    return
                self.log.error(
                    f"[FEATURE FLAGS] Cache provider should_fetch error: {e}"
                )
                # Fail-safe: fetch from API if cache provider errors
                should_fetch = True

        if self._flag_definition_cache_provider_is_closed():
            return
        if not should_fetch:
            if self._load_flag_definitions_from_cache_provider():
                return
            if self._definitions_loaded:
                return
            # Emergency fallback: with no flags loaded there is no other way to
            # recover from an empty or failing cache.
            self.log.debug(
                "[FEATURE FLAGS] Cache unavailable and no flags loaded, falling back to API fetch"
            )

        if self._flag_definition_cache_provider_is_closed():
            # A poll that outlived shutdown must not start a fetch either.
            return
        self._fetch_feature_flags_from_api(wait_for_exchange=wait_for_exchange)

    def _load_flag_definitions_from_cache_provider(self) -> bool:
        """Install definitions from the cache provider.

        Returns False, keeping the loaded definitions, when the cache is empty or
        the provider fails.
        """
        if (
            self._flag_definition_cache_provider is None
            or self._flag_definition_cache_provider_closed
        ):
            return False
        try:
            cached_data = self._call_flag_definition_cache_provider(
                "get_flag_definitions"
            )
            if cached_data is None:
                return False
            try:
                cached_data = _validated_cache_data(cached_data)
            except _MalformedFlagDefinitionCacheData as e:
                self.log.error(
                    f"[FEATURE FLAGS] Cache provider returned malformed flag definitions: {e}"
                )
                return False
            self.log.debug(
                "[FEATURE FLAGS] Using cached flag definitions from external cache"
            )
            old_fingerprint = self._update_flag_state(
                _with_cached_v2_flags(cached_data), _from_cache=True
            )
        except Exception as e:
            if not self._flag_definition_cache_provider_is_closed():
                self.log.error(f"[FEATURE FLAGS] Cache provider get error: {e}")
            return False

        self._warn_unresolvable_flags()
        if isinstance(self.flag_cache, RedisFlagCache):
            self.flag_cache._invalidate_snapshot(old_fingerprint)
        self._last_feature_flag_poll = datetime.now(tz=timezone.utc)
        return True

    def _has_local_evaluation_auth(self) -> bool:
        """Whether the client can authenticate a flag definitions request."""
        return bool(self.personal_api_key) or self._workload_tokens is not None

    def _fetch_feature_flags_from_api(self, *, wait_for_exchange: bool = True):
        """Fetch feature flags from the PostHog API.

        With ``wait_for_exchange=False``, as for a load that a flag evaluation
        starts, only the first workload token exchange is waited for.
        """
        tokens = self._workload_tokens
        personal_api_key = self.personal_api_key
        if not self._has_local_evaluation_auth():
            self.log.warning(
                "[FEATURE FLAGS] You have to specify a secret_key to use feature flags."
            )
            return

        with self._flag_definition_publication_lock:
            self._flag_definition_fetch_generation += 1
            fetch_generation = self._flag_definition_fetch_generation
            request_etag = self._flags_etag

        cache_data_to_store: Optional[FlagDefinitionCacheData] = None
        old_fingerprint: Optional[str] = None

        def send(credential: str):
            # v=2 selects the feed with config version 2 definitions. For a project
            # without them, and on a server that ignores v, the body is the same.
            return get(
                credential,
                f"/flags/definitions?token={self.api_key}&send_cohorts&v=2",
                self.host,
                timeout=_FLAG_DEFINITIONS_TIMEOUT_SECONDS,
                etag=request_etag,
            )

        try:
            if tokens is None:
                response = send(cast(str, personal_api_key))
            else:
                response = tokens.send(send, wait=wait_for_exchange)
                if response is None:
                    # The skipped refresh leaves its fetch generation
                    # unpublished, which neither blocks nor discards another fetch.
                    return

            # Canonical serialization and parsing can be expensive; do them before
            # publication.
            fingerprint: Optional[str] = None
            parsed_v2_definitions: Optional[Dict[str, _ParsedDefinition]] = None
            project_timezone: Optional[_ProjectTimezone] = None
            if response.data is not None and not response.not_modified:
                fingerprint = self._hash_flag_definitions(response.data)
                parsed_v2_definitions = _parse_definitions(response.data["flags"] or [])
                project_timezone = _read_project_timezone(response.data)

            with self._flag_definition_publication_lock:
                if fetch_generation <= self._flag_definition_published_generation:
                    self.log.debug(
                        "[FEATURE FLAGS] Ignoring stale flag definition response"
                    )
                    self._last_feature_flag_poll = datetime.now(tz=timezone.utc)
                    return

                # A 304 is valid only for the ETag used by this request. Another
                # overlapping response may already have installed newer definitions.
                if response.not_modified:
                    if self._flags_etag != request_etag:
                        self.log.debug(
                            "[FEATURE FLAGS] Ignoring stale 304 flag definition response"
                        )
                        self._last_feature_flag_poll = datetime.now(tz=timezone.utc)
                        return

                    self._flags_etag = response.etag
                    self._flag_definition_published_generation = fetch_generation
                    self._flag_definition_cache_generation = fetch_generation
                    self.log.debug(
                        "[FEATURE FLAGS] Flags not modified (304), using cached data"
                    )
                    self._last_successful_flag_poll = datetime.now(tz=timezone.utc)
                    self._last_feature_flag_poll = datetime.now(tz=timezone.utc)
                    return

                if response.data is None:
                    self.log.error(
                        "[FEATURE FLAGS] Unexpected empty response data in non-304 response"
                    )
                    return

                old_fingerprint = self._update_flag_state(
                    response.data,
                    _fingerprint=fingerprint,
                    _parsed_v2_definitions=parsed_v2_definitions,
                    _project_timezone=project_timezone,
                )

                if self._flag_definition_cache_provider is not None:
                    cache_data_to_store = self._flag_definitions_for_cache()

                # Publish the ETag only after its matching flag state is installed.
                self._flags_etag = response.etag
                self._flag_definition_published_generation = fetch_generation
                self._flag_definition_cache_generation = fetch_generation
                self._last_successful_flag_poll = datetime.now(tz=timezone.utc)

            self._warn_unresolvable_flags()

            if (
                cache_data_to_store
                and self._flag_definition_cache_provider is not None
                and not self._flag_definition_cache_provider_closed
            ):
                # Keep provider I/O out of the publication lock. The separate lock
                # preserves cache write order without delaying newer API fetches or
                # in-memory publication.
                with self._flag_definition_cache_write_lock:
                    with self._flag_definition_publication_lock:
                        # Shutdown may have closed the provider while this fetch
                        # ran: skip the store quietly.
                        should_store = (
                            fetch_generation == self._flag_definition_cache_generation
                            and not self._flag_definition_cache_provider_closed
                        )
                    if should_store:
                        try:
                            self._call_flag_definition_cache_provider(
                                "on_flag_definitions_received", cache_data_to_store
                            )
                        except Exception as e:
                            if not self._flag_definition_cache_provider_is_closed():
                                self.log.error(
                                    f"[FEATURE FLAGS] Cache provider store error: {e}"
                                )
                            # Flags are already in memory, so continue normally

        except APIError as e:
            with self._flag_definition_publication_lock:
                if fetch_generation <= self._flag_definition_published_generation:
                    self.log.debug("[FEATURE FLAGS] Ignoring stale API error response")
                elif e.status == 401 and tokens is not None:
                    # Unlike a refused key, a refused workload token keeps the
                    # loaded definitions: the next exchange may be accepted.
                    self.log.error(
                        "[FEATURE FLAGS] Error loading feature flags: %s. PostHog "
                        "refused the workload identity token; check the project's "
                        "workload trust policy.",
                        e.message,
                    )
                    if self.feature_flags is None:
                        # Nothing was loaded. Empty definitions evaluate the
                        # same way, but stop each flag evaluation from loading
                        # again with the refused token; polling still
                        # refreshes. They don't count as loaded, so reads
                        # without polling still retry with their backoff, and
                        # the generation stays, so a later fetch publishes.
                        self._set_feature_flags([], {})
                elif e.status == 401:
                    detail = (
                        f"Error loading feature flags: {e.message}. "
                        "Please verify both your project_api_key and secret_key. "
                        "More information: https://posthog.com/docs/api/overview"
                    )
                    self.log.error("[FEATURE FLAGS] %s", detail)
                    self._set_feature_flags([], {})
                    self.group_type_mapping = {}
                    self.cohorts = {}
                    self._property_matching_version = 1
                    self._project_timezone = _UNKNOWN_TIMEZONE
                    old_fingerprint = self._flag_definition_fingerprint
                    self._flag_definition_fingerprint = ""
                    self._flags_etag = None
                    self._flag_definition_published_generation = fetch_generation
                    self._flag_definition_cache_generation = fetch_generation

                    # Only invalidate cached results when there were definitions to clear.
                    if self.flag_cache and old_fingerprint:
                        self.flag_definition_version += 1
                        self.flag_cache._advance_generation(
                            self.flag_definition_version,
                            self._flag_definition_fingerprint,
                        )

                    if self.debug:
                        raise APIError(status=401, message=detail)
                elif e.status == 402:
                    self.log.warning(
                        "[FEATURE FLAGS] PostHog feature flags quota limited, resetting feature flag data.  Learn more about billing limits at https://posthog.com/docs/billing/limits-alerts"
                    )
                    # Reset all feature flag data when quota limited
                    self._set_feature_flags([], {})
                    self.group_type_mapping = {}
                    self.cohorts = {}
                    self._property_matching_version = 1
                    self._project_timezone = _UNKNOWN_TIMEZONE
                    old_fingerprint = self._flag_definition_fingerprint
                    self._flag_definition_fingerprint = ""
                    self._flags_etag = None
                    self._flag_definition_published_generation = fetch_generation
                    self._flag_definition_cache_generation = fetch_generation

                    # Invalidate results without waiting for external cache I/O, but only
                    # when there were definitions to clear.
                    if self.flag_cache and old_fingerprint:
                        self.flag_definition_version += 1
                        self.flag_cache._advance_generation(
                            self.flag_definition_version,
                            self._flag_definition_fingerprint,
                        )

                    if self.debug:
                        raise APIError(
                            status=402,
                            message="PostHog feature flags quota limited",
                        )
                else:
                    self.log.error(f"[FEATURE FLAGS] Error loading feature flags: {e}")
        except Exception as e:
            if self.enable_local_evaluation and self.poll_interval:
                self.log.warning(
                    "[FEATURE FLAGS] Fetching feature flags failed with following error. We will retry in %s seconds."
                    % self.poll_interval
                )
            else:
                self.log.warning(
                    "[FEATURE FLAGS] Fetching feature flags failed with following error."
                )
            self.log.warning(e)
        finally:
            # Legacy readers ignore snapshot metadata. Cleanup is best effort and
            # must not hold the publication lock, including when debug raises.
            if isinstance(self.flag_cache, RedisFlagCache):
                self.flag_cache._invalidate_snapshot(old_fingerprint)

        self._last_feature_flag_poll = datetime.now(tz=timezone.utc)

    def _can_load_flag_definitions(self) -> bool:
        # A provider alone does not enable local evaluation: the opt-out wins.
        return self._has_local_evaluation_auth() or bool(
            self._flag_definition_cache_provider is not None
            and self.enable_local_evaluation
        )

    def load_feature_flags(self):
        """
        Load feature flags for local evaluation.

        Requires ``secret_key`` or ``workload_identity``, or a ``flag_definition_cache_provider`` with
        ``enable_local_evaluation=True``, in which case definitions are read only
        from the provider cache. Loads definitions synchronously on the calling
        thread, and starts background polling every ``poll_interval`` seconds
        unless ``poll_interval`` is ``0`` or ``None``, or
        ``enable_local_evaluation=False``.

        Examples:
            ```python
            posthog.load_feature_flags()
            ```

        Category:
            Feature flags
        """
        self._load_feature_flags_and_start_poller()

    def _load_feature_flags_and_start_poller(
        self, *, wait_for_exchange: bool = True
    ) -> None:
        if self.disabled:
            with self._flag_definition_publication_lock:
                self.feature_flags = []
                self._property_matching_version = 1
                self._project_timezone = _UNKNOWN_TIMEZONE
            return

        if not self._can_load_flag_definitions():
            self.log.warning(
                "[FEATURE FLAGS] You have to specify a secret_key to use feature flags."
            )
            with self._flag_definition_publication_lock:
                self.feature_flags = []
                self._property_matching_version = 1
                self._project_timezone = _UNKNOWN_TIMEZONE
            return

        load_error = None
        try:
            self._load_feature_flags_tracking_failures(
                from_read=False, wait_for_exchange=wait_for_exchange
            )
        except Exception as e:
            load_error = e

        with self._lifecycle_lock:
            # A load that finishes after shutdown or join started must not start
            # a poller that nothing would stop.
            if (
                self.enable_local_evaluation
                and self.poll_interval
                and not (self.poller and self.poller.is_alive())
                and not self._shutdown_requested
                and not self._join_requested
            ):
                self.poller = Poller(
                    interval=timedelta(seconds=self.poll_interval),
                    execute=self._load_feature_flags,
                )
                self.poller.start()

        if load_error is not None:
            raise load_error

    def _load_feature_flags_for_read(self) -> None:
        """Load definitions for a read that needs them and none have loaded yet.

        With polling disabled, a read retries only when no load is in flight and
        the backoff since the last failed attempt has passed. The load does not
        wait for a workload token exchange other than the first.
        """
        if not self._can_load_flag_definitions():
            return
        # A client without a key only reads the cache, which its running poller
        # keeps retrying, so a cold cache doesn't cost every flag read a provider
        # call on the caller's thread.
        if (
            not self._has_local_evaluation_auth()
            and self.poller
            and self.poller.is_alive()
        ):
            return
        # enable_local_evaluation=False with a polling interval keeps its 8.x
        # behaviour; an explicit poll_interval=0 or None uses the read backoff.
        if self.poll_interval or self.disabled:
            if self.feature_flags is None:
                self._load_feature_flags_and_start_poller(wait_for_exchange=False)
            return
        if not self._definitions_loaded:
            self._load_feature_flags_tracking_failures(
                from_read=True, wait_for_exchange=False
            )

    def _load_feature_flags_tracking_failures(
        self, *, from_read: bool, wait_for_exchange: bool = True
    ) -> None:
        thread_id = threading.get_ident()
        with self._definition_load_retry_lock:
            if (
                from_read
                and self._definition_loads_in_flight
                and thread_id not in self._definition_loading_thread_ids
            ):
                # Use the in-flight load's result rather than evaluating without
                # definitions. A read from the loading thread itself must not wait.
                self._definition_load_finished.wait_for(
                    lambda: self._definitions_loaded
                    or not self._definition_loads_in_flight,
                    timeout=_DEFINITION_LOAD_WAIT_SECONDS,
                )
            if from_read and (
                self._definitions_loaded
                or self._definition_loads_in_flight
                or self._definition_load_clock() < self._next_definition_load_retry_at
            ):
                return
            self._definition_loads_in_flight += 1
            self._definition_loading_thread_ids.append(thread_id)
        try:
            self._load_feature_flags(wait_for_exchange=wait_for_exchange)
        finally:
            with self._definition_load_retry_lock:
                self._definition_loads_in_flight -= 1
                self._definition_loading_thread_ids.remove(thread_id)
                self._definition_load_finished.notify_all()
                if not self._definitions_loaded:
                    self._failed_definition_loads += 1
                    backoff = min(
                        _DEFINITION_LOAD_RETRY_BACKOFF_SECONDS
                        * 2 ** min(self._failed_definition_loads - 1, 4),
                        _MAX_DEFINITION_LOAD_RETRY_BACKOFF_SECONDS,
                    )
                    self._next_definition_load_retry_at = (
                        self._definition_load_clock() + backoff
                    )

    def _compute_flag_locally(
        self,
        feature_flag,
        distinct_id,
        *,
        groups=None,
        person_properties=None,
        group_properties=None,
        warn_on_unknown_groups=True,
        device_id=None,
        _definition_snapshot: Optional[_LocalEvaluationSnapshot] = None,
    ) -> Union[FlagValue, FeatureFlag]:
        """Evaluate a loaded definition by the evaluator of its config version.

        Returns the value of a config version 1 flag, or the record of a config
        version 2 flag, which is the record a ``/flags?v=4`` response gives. Raises
        ``InconclusiveMatchError`` or ``RequiresServerEvaluation`` when local
        evaluation cannot give the flag a value.
        """
        snapshot = (
            _definition_snapshot
            if _definition_snapshot is not None
            else self._local_evaluation_snapshot()
        )
        return self._compute_flag_with_context(
            feature_flag,
            _FlagEvaluationContext(
                distinct_id,
                groups or {},
                person_properties or {},
                group_properties or {},
                snapshot["group_type_mapping"],
                device_id,
            ),
            snapshot,
            warn_on_unknown_groups,
        )

    @staticmethod
    def _compute_flag_with_context(
        feature_flag,
        evaluation_context: _FlagEvaluationContext,
        snapshot: _LocalEvaluationSnapshot,
        warn_on_unknown_groups: bool,
    ) -> Union[FlagValue, FeatureFlag]:
        if not _is_config_version_1(feature_flag):
            return _evaluate_definition(
                feature_flag,
                snapshot["parsed_v2_definitions"],
                distinct_id=evaluation_context.distinct_id,
                properties=_without_known_absent_markers(
                    evaluation_context.person_properties
                ),
                property_matching_version=snapshot.get("property_matching_version", 1),
                timezone=snapshot["project_timezone"],
            )

        return _compute_flag_locally(
            feature_flag,
            evaluation_context,
            cohort_properties=snapshot["cohorts"],
            flags_by_key=snapshot["flags_by_key"],
            property_matching_version=snapshot.get("property_matching_version", 1),
            timezone=snapshot["project_timezone"],
            evaluation_cache={},
            warn_on_unknown_groups=warn_on_unknown_groups,
        )

    def feature_enabled(
        self,
        key: str,
        distinct_id: ID_TYPES,
        *,
        groups: Optional[Mapping[str, Union[str, int]]] = None,
        person_properties: Optional[Dict[str, Any]] = None,
        group_properties: Optional[Dict[str, Dict[str, Any]]] = None,
        only_evaluate_locally: bool = False,
        send_feature_flag_events: bool = True,
        disable_geoip: Optional[bool] = None,
        device_id: Optional[str] = None,
        person_property_keys_known_absent: Optional[Iterable[str]] = None,
        group_property_keys_known_absent: Optional[Mapping[str, Iterable[str]]] = None,
    ) -> Optional[bool]:
        """
        Check if a feature flag is enabled for a user.

        `feature_enabled` is deprecated and will be removed in a future major version. Use
        `posthog.evaluate_flags(distinct_id, ...)` and call `flags.is_enabled(key)` instead. This
        consolidates flag evaluation into a single `/flags` request per incoming request.

        Args:
            key: The feature flag key.
            distinct_id: The distinct ID of the user.
            groups: A dictionary of group information.
            person_properties: A dictionary of person properties.
            group_properties: A dictionary of group properties.
            only_evaluate_locally: Whether to only evaluate locally.
            send_feature_flag_events: Whether to send feature flag events.
            disable_geoip: Whether to disable GeoIP for this request.
            device_id: The device ID for this request.
            person_property_keys_known_absent: Person property keys known to be absent.
                See ``evaluate_flags``.
            group_property_keys_known_absent: Group property keys known to be absent,
                keyed by group type. See ``evaluate_flags``.

        Examples:
            ```python
            is_my_flag_enabled = posthog.feature_enabled('flag-key', 'distinct_id_of_your_user')
            if is_my_flag_enabled:
                # Do something differently for this user
                # Optional: fetch the payload
                matched_flag_payload = posthog.get_feature_flag_payload('flag-key', 'distinct_id_of_your_user')
            ```

        Category:
            Feature flags
        """
        warnings.warn(
            "`feature_enabled` is deprecated and will be removed in a future major version. "
            "Use `posthog.evaluate_flags(distinct_id, ...)` and call `flags.is_enabled(key)` "
            "instead — this consolidates flag evaluation into a single `/flags` request per "
            "incoming request.",
            DeprecationWarning,
            stacklevel=2,
        )
        # Bypass the public `get_feature_flag` so the user only sees a single deprecation
        # warning per call, not three (feature_enabled → get_feature_flag → get_feature_flag_result).
        flag_result = self._get_feature_flag_result(
            key,
            distinct_id,
            groups=groups,
            person_properties=person_properties,
            group_properties=group_properties,
            only_evaluate_locally=only_evaluate_locally,
            send_feature_flag_events=send_feature_flag_events,
            disable_geoip=disable_geoip,
            device_id=device_id,
            person_property_keys_known_absent=person_property_keys_known_absent,
            group_property_keys_known_absent=group_property_keys_known_absent,
        )
        response = flag_result.get_value() if flag_result else None

        if response is None:
            return None
        return bool(response)

    @staticmethod
    def _known_absent_listing_digest(
        person_keys_known_absent: Optional[list[str]],
        group_keys_known_absent: Optional[dict[str, list[str]]],
    ) -> Optional[str]:
        """Return the digest the fallback cache stores with this evaluation.

        Known-absent keys can change a flag's value, so a cached result is only
        served to a call with the same listing. Equivalent listings (any order,
        repeats) share a digest; an unlisted call has none."""
        if not person_keys_known_absent and not group_keys_known_absent:
            return None
        listing = json.dumps(
            [
                sorted(set(person_keys_known_absent or [])),
                sorted(
                    (group_type, sorted(set(keys)))
                    for group_type, keys in (group_keys_known_absent or {}).items()
                ),
            ],
            separators=(",", ":"),
        )
        return _hashlib.sha256(listing.encode("utf-8")).hexdigest()

    def _get_stale_flag_fallback(
        self, distinct_id: ID_TYPES, key: str, listing_digest: Optional[str] = None
    ) -> Optional[FeatureFlagResult]:
        """Returns a stale cached flag value if available, otherwise None."""
        if self.flag_cache:
            # Only a result cached with the same listing is served.
            stale_result = self.flag_cache._get_stale_cached_flag(
                distinct_id, key, listing_digest=listing_digest
            )
            if isinstance(stale_result, FeatureFlagResult):
                self.log.info(
                    f"[FEATURE FLAGS] Using stale cached value for flag {key}"
                )
                return stale_result
        return None

    def _get_feature_flag_result(
        self,
        key: str,
        distinct_id: ID_TYPES,
        *,
        override_match_value: Optional[FlagValue] = None,
        groups: Optional[Mapping[str, Union[str, int]]] = None,
        person_properties: Optional[Dict[str, Any]] = None,
        group_properties: Optional[Dict[str, Dict[str, Any]]] = None,
        only_evaluate_locally: bool = False,
        send_feature_flag_events: bool = True,
        disable_geoip: Optional[bool] = None,
        device_id: Optional[str] = None,
        person_property_keys_known_absent: Optional[Iterable[str]] = None,
        group_property_keys_known_absent: Optional[Mapping[str, Iterable[str]]] = None,
    ) -> Optional[FeatureFlagResult]:
        person_keys_known_absent, group_keys_known_absent = _validate_known_absent_keys(
            person_property_keys_known_absent, group_property_keys_known_absent
        )
        if self.disabled:
            return None

        groups = _groups_in_request(groups)
        person_properties, group_properties = (
            self._add_local_person_and_group_properties(
                groups,
                person_properties or {},
                group_properties or {},
            )
        )
        # Ensure non-None values for type checking
        person_properties = person_properties or {}
        group_properties = group_properties or {}

        flag_result = None
        flag_details = None
        # Whether flag_details supplied the value this read reports. Only then may the
        # read report config version 2 attribution or send $experiment_exposure.
        value_from_details = False
        request_id = None
        evaluated_at = None
        feature_flag_error: Optional[str] = None
        remote_minimal_flag_called_events = False

        # Resolve device_id from context if not provided
        if device_id is None:
            device_id = get_context_device_id()

        flag_value, snapshot = self._locally_evaluate_flag(
            key,
            distinct_id,
            groups,
            person_properties,
            group_properties,
            device_id,
            match_value=override_match_value,
            person_keys_known_absent=person_keys_known_absent,
            group_keys_known_absent=group_keys_known_absent,
        )
        local_definition_version = snapshot["flag_definition_version"]
        flag_was_locally_evaluated = flag_value is not None
        listing_digest = self._known_absent_listing_digest(
            person_keys_known_absent, group_keys_known_absent
        )

        if isinstance(flag_value, FeatureFlagResult):
            # A payload read for a match value that needs no evaluation: any value of
            # a version 1 flag, or a value without a payload in a config version 2
            # flag. Nothing was evaluated, so nothing is cached.
            flag_result = flag_value
        elif isinstance(flag_value, FeatureFlag):
            # A config version 2 flag: read its record as a remote one is read.
            flag_details = flag_value
            flag_result = FeatureFlagResult.from_flag_details(
                flag_details, override_match_value
            )
            if self.flag_cache:
                # Cache the evaluation, not a payload lookup override.
                cached_details_result = FeatureFlagResult.from_flag_details(
                    flag_details
                )
                if cached_details_result:
                    self.flag_cache._set_cached_flag(
                        distinct_id,
                        key,
                        cached_details_result,
                        local_definition_version,
                        listing_digest=listing_digest,
                    )
            value_from_details = override_match_value is None
        elif flag_value is not None:
            lookup_match_value = (
                override_match_value if override_match_value is not None else flag_value
            )
            payload = (
                self._compute_payload_locally(
                    key, lookup_match_value, _definition_snapshot=snapshot
                )
                if lookup_match_value is not None
                else None
            )
            flag_result = FeatureFlagResult.from_value_and_payload(
                key, lookup_match_value, payload
            )

            # Cache the local evaluation, not a payload lookup override.
            cached_flag_result = flag_result
            if override_match_value is not None:
                cached_flag_result = FeatureFlagResult.from_value_and_payload(
                    key,
                    flag_value,
                    self._compute_payload_locally(
                        key, flag_value, _definition_snapshot=snapshot
                    ),
                )
            if self.flag_cache and cached_flag_result:
                # The cache rejects invalidated generations, including writes
                # already in flight when new definitions are published.
                self.flag_cache._set_cached_flag(
                    distinct_id,
                    key,
                    cached_flag_result,
                    local_definition_version,
                    listing_digest=listing_digest,
                )
        elif only_evaluate_locally:
            if self.feature_flags is None:
                self.log.warning(
                    "[FEATURE FLAGS] Local evaluation called but feature flag definitions are not loaded yet. "
                    "Returning None. You can call load_feature_flags() to load flags explicitly."
                )
        else:
            try:
                (
                    flag_details,
                    request_id,
                    evaluated_at,
                    errors_while_computing,
                    remote_minimal_flag_called_events,
                ) = self._get_feature_flag_details_from_server(
                    key,
                    distinct_id,
                    groups,
                    person_properties,
                    group_properties,
                    disable_geoip,
                    device_id=device_id,
                    person_property_keys_known_absent=person_keys_known_absent,
                    group_property_keys_known_absent=group_keys_known_absent,
                )
                errors = []
                if errors_while_computing:
                    errors.append(FeatureFlagError.ERRORS_WHILE_COMPUTING)
                if flag_details is None:
                    errors.append(FeatureFlagError.FLAG_MISSING)
                elif flag_details._server_marked_failed:
                    errors.append(FeatureFlagError.EVALUATION_FAILED)
                if errors:
                    feature_flag_error = ",".join(errors)

                flag_result = FeatureFlagResult.from_flag_details(
                    flag_details, override_match_value
                )

                if (
                    flag_details is not None
                    and flag_details._malformed_field is not None
                ):
                    # The record could not be read, so it reads as disabled. It must
                    # not replace the last good cached value, which it falls back to
                    # like a failed request, and it reports what a failed request
                    # reports: an unknown error and no request details.
                    feature_flag_error = FeatureFlagError.UNKNOWN_ERROR
                    request_id = None
                    evaluated_at = None
                    flag_result = (
                        self._get_stale_flag_fallback(distinct_id, key, listing_digest)
                        or flag_result
                    )
                # The request-start generation is an invalidation boundary, not
                # a claim about the server's definitions. Refresh rejects late writes.
                elif self.flag_cache and flag_result:
                    self.flag_cache._set_cached_remote_flag(
                        distinct_id,
                        key,
                        flag_result,
                        local_definition_version,
                        listing_digest=listing_digest,
                    )

                self.log.debug(
                    f"Successfully computed flag remotely: #{key} -> #{flag_result}"
                )
                # A successful payload override reports the caller's value. A failed
                # record keeps its config version and reason code, never the override.
                value_from_details = flag_details is not None and (
                    override_match_value is None or flag_details._server_marked_failed
                )
            except QuotaLimitError as e:
                self.log.warning(f"[FEATURE FLAGS] Quota limit exceeded: {e}")
                feature_flag_error = FeatureFlagError.QUOTA_LIMITED
                flag_result = self._get_stale_flag_fallback(
                    distinct_id, key, listing_digest
                )
            except RequestsTimeout as e:
                self.log.warning(f"[FEATURE FLAGS] Request timed out: {e}")
                feature_flag_error = FeatureFlagError.TIMEOUT
                flag_result = self._get_stale_flag_fallback(
                    distinct_id, key, listing_digest
                )
            except RequestsConnectionError as e:
                self.log.warning(f"[FEATURE FLAGS] Connection error: {e}")
                feature_flag_error = FeatureFlagError.CONNECTION_ERROR
                flag_result = self._get_stale_flag_fallback(
                    distinct_id, key, listing_digest
                )
            except APIError as e:
                self.log.warning(f"[FEATURE FLAGS] API error: {e}")
                feature_flag_error = FeatureFlagError.api_error(e.status)
                flag_result = self._get_stale_flag_fallback(
                    distinct_id, key, listing_digest
                )
            except Exception as e:
                self.log.exception(f"[FEATURE FLAGS] Unable to get flag remotely: {e}")
                feature_flag_error = FeatureFlagError.UNKNOWN_ERROR
                flag_result = self._get_stale_flag_fallback(
                    distinct_id, key, listing_digest
                )

        if send_feature_flag_events:
            # Locally-evaluated flags carry has_experiment in the stored definition;
            # remotely-evaluated flags carry it in the response metadata. None when
            # the server (older deployment) does not report it.
            has_experiment: Optional[bool] = None
            # Source the gate the same way as has_experiment above; see
            # _capture_feature_flag_called_if_needed for why.
            minimal_flag_called_events = self._minimal_flag_called_events
            # Remotely-evaluated flags and the local record of a config version 2 flag
            # carry id and version in the record metadata; locally-evaluated version 1
            # flags read them from the definition that produced the value.
            local_flag_id: Optional[int] = None
            local_flag_version: Optional[int] = None
            if flag_was_locally_evaluated:
                local_def = snapshot["flags_by_key"].get(key)
                if isinstance(local_def, dict):
                    has_experiment = _parse_has_experiment(
                        local_def.get("has_experiment")
                    )
                    if flag_details is None:
                        local_flag_id = local_def.get("id")
                        local_flag_version = local_def.get("version")
            elif isinstance(flag_details, FeatureFlag):
                has_experiment = _metadata_has_experiment(flag_details.metadata)
                minimal_flag_called_events = remote_minimal_flag_called_events

            self._capture_feature_flag_called(
                distinct_id,
                key,
                flag_result.get_value() if flag_result else None,
                flag_result.payload if flag_result else None,
                flag_was_locally_evaluated,
                groups,
                disable_geoip,
                request_id,
                evaluated_at,
                flag_details,
                feature_flag_error,
                has_experiment,
                minimal_flag_called_events,
                local_flag_id=local_flag_id,
                local_flag_version=local_flag_version,
                value_from_details=value_from_details,
            )

        return flag_result

    def get_feature_flag_result(
        self,
        key: str,
        distinct_id: ID_TYPES,
        *,
        groups: Optional[Mapping[str, Union[str, int]]] = None,
        person_properties: Optional[Dict[str, Any]] = None,
        group_properties: Optional[Dict[str, Dict[str, Any]]] = None,
        only_evaluate_locally: bool = False,
        send_feature_flag_events: bool = True,
        disable_geoip: Optional[bool] = None,
        device_id: Optional[str] = None,
        person_property_keys_known_absent: Optional[Iterable[str]] = None,
        group_property_keys_known_absent: Optional[Mapping[str, Iterable[str]]] = None,
    ) -> Optional[FeatureFlagResult]:
        """
        Get a FeatureFlagResult object which contains the flag result and payload for a key by evaluating locally or remotely
        depending on whether local evaluation is enabled and the flag can be locally evaluated.
        This also captures the `$feature_flag_called` event unless `send_feature_flag_events` is `False`.
        When the flag's config version 2 record is a complete experiment split (an
        experiment rule with a rule ID and a variant key), it also captures the
        `$experiment_exposure` event, once per distinct ID, groups, flag, rule and variant.

        Examples:
            ```python
            flag_result = posthog.get_feature_flag_result('flag-key', 'distinct_id_of_your_user')
            if flag_result and flag_result.get_value() == 'variant-key':
                # Do something differently for this user
                # Optional: fetch the payload
                matched_flag_payload = flag_result.payload
            ```

        Args:
            key: The feature flag key.
            distinct_id: The distinct ID of the user.
            groups: A dictionary of group information.
            person_properties: A dictionary of person properties.
            group_properties: A dictionary of group properties.
            only_evaluate_locally: Whether to only evaluate locally.
            send_feature_flag_events: Whether to send feature flag events.
            disable_geoip: Whether to disable GeoIP for this request.
            device_id: The device ID for this request.
            person_property_keys_known_absent: Person property keys known to be absent.
                See ``evaluate_flags``.
            group_property_keys_known_absent: Group property keys known to be absent,
                keyed by group type. See ``evaluate_flags``.

        Returns:
            Optional[FeatureFlagResult]: The evaluated result, including a healthy
                disabled flag, or None when no result is available (for example,
                a missing flag or a server-marked failure without a successful fallback).
        """
        return self._get_feature_flag_result(
            key,
            distinct_id,
            groups=groups,
            person_properties=person_properties,
            group_properties=group_properties,
            only_evaluate_locally=only_evaluate_locally,
            send_feature_flag_events=send_feature_flag_events,
            disable_geoip=disable_geoip,
            device_id=device_id,
            person_property_keys_known_absent=person_property_keys_known_absent,
            group_property_keys_known_absent=group_property_keys_known_absent,
        )

    def get_feature_flag(
        self,
        key: str,
        distinct_id: ID_TYPES,
        *,
        groups: Optional[Mapping[str, Union[str, int]]] = None,
        person_properties: Optional[Dict[str, Any]] = None,
        group_properties: Optional[Dict[str, Dict[str, Any]]] = None,
        only_evaluate_locally: bool = False,
        send_feature_flag_events: bool = True,
        disable_geoip: Optional[bool] = None,
        device_id: Optional[str] = None,
        person_property_keys_known_absent: Optional[Iterable[str]] = None,
        group_property_keys_known_absent: Optional[Mapping[str, Iterable[str]]] = None,
    ) -> Optional[FlagValue]:
        """
        Get multivariate feature flag value for a user.

        `get_feature_flag` is deprecated and will be removed in a future major version. Use
        `posthog.evaluate_flags(distinct_id, ...)` and call `flags.get_flag(key)` instead. This
        consolidates flag evaluation into a single `/flags` request per incoming request.

        Args:
            key: The feature flag key.
            distinct_id: The distinct ID of the user.
            groups: A dictionary of group information.
            person_properties: A dictionary of person properties.
            group_properties: A dictionary of group properties.
            only_evaluate_locally: Whether to only evaluate locally.
            send_feature_flag_events: Whether to send feature flag events.
            disable_geoip: Whether to disable GeoIP for this request.
            device_id: The device ID for this request.
            person_property_keys_known_absent: Person property keys known to be absent.
                See ``evaluate_flags``.
            group_property_keys_known_absent: Group property keys known to be absent,
                keyed by group type. See ``evaluate_flags``.

        Examples:
            ```python
            enabled_variant = posthog.get_feature_flag('flag-key', 'distinct_id_of_your_user')
            if enabled_variant == 'variant-key': # replace 'variant-key' with the key of your variant
                # Do something differently for this user
                # Optional: fetch the payload
                matched_flag_payload = posthog.get_feature_flag_payload('flag-key', 'distinct_id_of_your_user')
            ```

        Category:
            Feature flags
        """
        warnings.warn(
            "`get_feature_flag` is deprecated and will be removed in a future major version. "
            "Use `posthog.evaluate_flags(distinct_id, ...)` and call `flags.get_flag(key)` "
            "instead — this consolidates flag evaluation into a single `/flags` request per "
            "incoming request.",
            DeprecationWarning,
            stacklevel=2,
        )
        # Bypass the public `get_feature_flag_result` so the user only sees one deprecation
        # warning per call.
        feature_flag_result = self._get_feature_flag_result(
            key,
            distinct_id,
            groups=groups,
            person_properties=person_properties,
            group_properties=group_properties,
            only_evaluate_locally=only_evaluate_locally,
            send_feature_flag_events=send_feature_flag_events,
            disable_geoip=disable_geoip,
            device_id=device_id,
            person_property_keys_known_absent=person_property_keys_known_absent,
            group_property_keys_known_absent=group_property_keys_known_absent,
        )
        return feature_flag_result.get_value() if feature_flag_result else None

    def _locally_evaluate_flag(
        self,
        key: str,
        distinct_id: ID_TYPES,
        groups: Mapping[str, Union[str, int]],
        person_properties: dict[str, str],
        group_properties: dict[str, dict[str, Any]],
        device_id: Optional[str] = None,
        *,
        match_value: Optional[FlagValue] = None,
        person_keys_known_absent: Optional[list[str]] = None,
        group_keys_known_absent: Optional[dict[str, list[str]]] = None,
    ) -> tuple[
        Optional[Union[FlagValue, FeatureFlag, FeatureFlagResult]],
        _LocalEvaluationSnapshot,
    ]:
        """Return the local value, or the record of a config version 2 flag, and the
        definitions it came from, for consistent payload lookup.

        A payload read passes ``match_value``. A version 1 flag stores the payload of each
        value, so return the result with the payload of ``match_value``, without
        evaluating the flag. When the value has no payload in a config version 2 flag,
        return its result with no payload, without evaluating the flag.
        """
        self._load_feature_flags_for_read()
        response: Optional[Union[FlagValue, FeatureFlag, FeatureFlagResult]] = None

        snapshot = self._local_evaluation_snapshot()
        if snapshot["flags"]:
            flag = snapshot["flags_by_key"].get(key)
            if flag and match_value is not None and _is_config_version_1(flag):
                payload = self._compute_payload_locally(
                    key, match_value, _definition_snapshot=snapshot
                )
                return FeatureFlagResult.from_value_and_payload(
                    key, match_value, payload
                ), snapshot
            if (
                flag
                and match_value is not None
                and _v2_match_value_has_no_payload(
                    flag, snapshot["parsed_v2_definitions"], match_value
                )
            ):
                return FeatureFlagResult.from_value_and_payload(
                    key, match_value, None
                ), snapshot
            if flag:
                person_properties, group_properties = (
                    self._properties_for_local_evaluation(
                        distinct_id,
                        person_properties,
                        group_properties,
                        snapshot,
                        person_keys_known_absent,
                        group_keys_known_absent,
                    )
                )
                try:
                    response = self._compute_flag_with_context(
                        flag,
                        _FlagEvaluationContext(
                            distinct_id,
                            groups or {},
                            person_properties,
                            group_properties,
                            snapshot["group_type_mapping"],
                            device_id,
                        ),
                        snapshot,
                        warn_on_unknown_groups=True,
                    )
                    self.log.debug(
                        f"Successfully computed flag locally: {key} -> {response}"
                    )
                except (RequiresServerEvaluation, InconclusiveMatchError) as e:
                    self.log.debug(f"Failed to compute flag {key} locally: {e}")
                except Exception as e:
                    self.log.exception(
                        f"[FEATURE FLAGS] Error while computing variant locally: {e}"
                    )
        return response, snapshot

    def get_feature_flag_payload(
        self,
        key: str,
        distinct_id: ID_TYPES,
        *,
        match_value: Optional[FlagValue] = None,
        groups: Optional[Mapping[str, Union[str, int]]] = None,
        person_properties: Optional[Dict[str, Any]] = None,
        group_properties: Optional[Dict[str, Dict[str, Any]]] = None,
        only_evaluate_locally: bool = False,
        send_feature_flag_events: bool = False,
        disable_geoip: Optional[bool] = None,
        device_id: Optional[str] = None,
        person_property_keys_known_absent: Optional[Iterable[str]] = None,
        group_property_keys_known_absent: Optional[Mapping[str, Iterable[str]]] = None,
    ) -> Optional[object]:
        """
        Get the payload for a feature flag.

        `get_feature_flag_payload` is deprecated and will be removed in a future major version. Use
        `posthog.evaluate_flags(distinct_id, ...)` and call `flags.get_flag_payload(key)` instead. This
        consolidates flag evaluation into a single `/flags` request per incoming request.

        Args:
            key: The feature flag key.
            distinct_id: The distinct ID of the user.
            match_value: The specific flag value to get payload for.
            groups: A dictionary of group information.
            person_properties: A dictionary of person properties.
            group_properties: A dictionary of group properties.
            only_evaluate_locally: Whether to only evaluate locally.
            send_feature_flag_events: Deprecated. Use get_feature_flag() instead if you need events.
            disable_geoip: Whether to disable GeoIP for this request.
            device_id: The device ID for this request.
            person_property_keys_known_absent: Person property keys known to be absent.
                See ``evaluate_flags``.
            group_property_keys_known_absent: Group property keys known to be absent,
                keyed by group type. See ``evaluate_flags``.

        Returns:
            The payload associated with the matched feature flag value, or None.
            This method returns the payload only, not the FeatureFlagResult wrapper
            used internally to compute it.

        Examples:
            ```python
            flags = posthog.evaluate_flags('distinct_id_of_your_user')

            if flags.is_enabled('flag-key'):
                # Do something differently for this user
                # Optional: fetch the payload
                matched_flag_payload = flags.get_flag_payload('flag-key')
            ```

        Category:
            Feature flags
        """
        warnings.warn(
            "`get_feature_flag_payload` is deprecated and will be removed in a future major "
            "version. Use `posthog.evaluate_flags(distinct_id, ...)` and call "
            "`flags.get_flag_payload(key)` instead — this consolidates flag evaluation into "
            "a single `/flags` request per incoming request.",
            DeprecationWarning,
            stacklevel=2,
        )
        if send_feature_flag_events:
            warnings.warn(
                "send_feature_flag_events is deprecated in get_feature_flag_payload() and will be removed "
                "in a future version. Use get_feature_flag() if you want to send $feature_flag_called events.",
                DeprecationWarning,
                stacklevel=2,
            )

        feature_flag_result = self._get_feature_flag_result(
            key,
            distinct_id,
            override_match_value=match_value,
            groups=groups,
            person_properties=person_properties,
            group_properties=group_properties,
            only_evaluate_locally=only_evaluate_locally,
            send_feature_flag_events=send_feature_flag_events,
            disable_geoip=disable_geoip,
            device_id=device_id,
            person_property_keys_known_absent=person_property_keys_known_absent,
            group_property_keys_known_absent=group_property_keys_known_absent,
        )
        return feature_flag_result.payload if feature_flag_result else None

    def _get_feature_flag_details_from_server(
        self,
        key: str,
        distinct_id: ID_TYPES,
        groups: Mapping[str, Union[str, int]],
        person_properties: dict[str, str],
        group_properties: dict[str, dict[str, Any]],
        disable_geoip: Optional[bool],
        device_id: Optional[str] = None,
        person_property_keys_known_absent: Optional[list[str]] = None,
        group_property_keys_known_absent: Optional[dict[str, list[str]]] = None,
    ) -> tuple[Optional[FeatureFlag], Optional[str], Optional[int], bool, bool]:
        """
        Calls /flags and returns the flag details, request id, evaluated at timestamp,
        whether there were errors while computing flags, and this response's own
        minimal-flag-called-events gate (see _capture_feature_flag_called_if_needed
        for why the caller should use this over the client-wide gate).
        """
        resp_data = self._get_flags_decision(
            distinct_id,
            groups,
            person_properties,
            group_properties,
            disable_geoip,
            flag_keys_to_evaluate=[key],
            device_id=device_id,
            person_property_keys_known_absent=person_property_keys_known_absent,
            group_property_keys_known_absent=group_property_keys_known_absent,
        )
        request_id = resp_data.get("requestId")
        evaluated_at = resp_data.get("evaluatedAt")
        errors_while_computing = resp_data.get("errorsWhileComputingFlags", False)
        minimal_flag_called_events = resp_data.get("minimalFlagCalledEvents") is True
        flags = resp_data.get("flags")
        flag_details = flags.get(key) if flags else None
        return (
            flag_details,
            request_id,
            evaluated_at,
            errors_while_computing,
            minimal_flag_called_events,
        )

    def _capture_feature_flag_called(
        self,
        distinct_id: ID_TYPES,
        key: str,
        response: Optional[FlagValue],
        payload: Optional[str],
        flag_was_locally_evaluated: bool,
        groups: Mapping[str, Union[str, int]],
        disable_geoip: Optional[bool],
        request_id: Optional[str],
        evaluated_at: Optional[int],
        flag_details: Optional[FeatureFlag],
        feature_flag_error: Optional[str] = None,
        has_experiment: Optional[bool] = None,
        minimal_flag_called_events: bool = False,
        local_flag_id: Optional[int] = None,
        local_flag_version: Optional[int] = None,
        *,
        # Opt in when the record supplies the value or failed-record diagnostics.
        # Failed records keep config version and reason code, but send no exposure.
        value_from_details: bool = False,
    ):
        properties: dict[str, Any] = {
            "$feature_flag": key,
            "$feature_flag_response": response,
            "locally_evaluated": flag_was_locally_evaluated,
            f"$feature/{key}": response,
        }

        if payload is not None:
            # if payload is not a string, json serialize it to a string
            properties["$feature_flag_payload"] = payload

        if request_id:
            properties["$feature_flag_request_id"] = request_id
        if evaluated_at:
            properties["$feature_flag_evaluated_at"] = evaluated_at
        if isinstance(flag_details, FeatureFlag):
            if flag_details.reason and flag_details.reason.description:
                properties["$feature_flag_reason"] = flag_details.reason.description
            if isinstance(flag_details.metadata, FlagMetadata):
                if flag_details.metadata.version:
                    properties["$feature_flag_version"] = flag_details.metadata.version
                if flag_details.metadata.id:
                    properties["$feature_flag_id"] = flag_details.metadata.id
        if local_flag_version:
            properties["$feature_flag_version"] = local_flag_version
        if local_flag_id:
            properties["$feature_flag_id"] = local_flag_id
        if feature_flag_error:
            properties["$feature_flag_error"] = feature_flag_error

        self._capture_feature_flag_called_if_needed(
            distinct_id=distinct_id,
            key=key,
            response=response,
            properties=properties,
            groups=groups,
            disable_geoip=disable_geoip,
            has_experiment=has_experiment,
            minimal_flag_called_events=minimal_flag_called_events,
            details=flag_details,
            value_from_details=value_from_details,
        )

    def _capture_feature_flag_called_if_needed(
        self,
        *,
        distinct_id: ID_TYPES,
        key: str,
        response: Optional[FlagValue],
        properties: dict[str, Any],
        groups: Optional[Mapping[str, Union[str, int]]] = None,
        disable_geoip: Optional[bool] = None,
        has_experiment: Optional[bool] = None,
        minimal_flag_called_events: bool = False,
        details: Optional[FeatureFlag] = None,
        value_from_details: bool = False,
    ) -> None:
        """Send the flag events of a flag read: ``$feature_flag_called`` and, for an
        experiment split, ``$experiment_exposure``. See ``_capture_flag_events``.

        Shared by the single-flag evaluation path and the reads of a
        ``FeatureFlagEvaluations`` snapshot, so every read reports and dedupes
        identically. ``details`` is the record of the read: the parsed ``/flags``
        record, the local record of a config version 2 flag, or ``None`` for a
        locally evaluated version 1 flag. ``value_from_details`` includes a
        failed record supplying config-version and reason-code diagnostics despite
        having no value. Only a successful experiment split sends an exposure.
        """
        _capture_flag_events(
            self.capture,
            self.distinct_ids_feature_flags_reported,
            self._experiment_exposures_reported,
            distinct_id=distinct_id,
            key=key,
            response=response,
            properties=properties,
            groups=groups,
            capture_groups=groups or {},
            disable_geoip=disable_geoip,
            has_experiment=has_experiment,
            minimal_flag_called_events=minimal_flag_called_events,
            details=details,
            value_from_details=value_from_details,
        )

    def get_remote_config_payload(self, key: str):
        """
        Get the payload for a remote config feature flag.

        Args:
            key: The remote config feature flag key.

        Returns:
            The payload associated with the feature flag, or ``None`` if the
            client is disabled, no ``secret_key`` is configured, or the request
            fails. Encrypted payloads are decrypted by PostHog before being
            returned.

        Note:
            Requires ``secret_key`` for authentication.

        Category:
            Feature flags
        """
        if self.disabled:
            return None

        if self.personal_api_key is None:
            self.log.warning(
                "[FEATURE FLAGS] You have to specify a secret_key to fetch decrypted feature flag payloads."
            )
            return None

        try:
            return remote_config(
                self.personal_api_key,
                self.api_key,
                self.host,
                key,
                timeout=self.feature_flags_request_timeout_seconds,
            )
        except Exception as e:
            self.log.exception(
                f"[FEATURE FLAGS] Unable to get decrypted feature flag payload: {e}"
            )

    def _compute_payload_locally(
        self,
        key: str,
        match_value: FlagValue,
        *,
        _definition_snapshot: Optional[_LocalEvaluationSnapshot] = None,
    ) -> Optional[str]:
        payload = None
        snapshot = (
            _definition_snapshot
            if _definition_snapshot is not None
            else self._local_evaluation_snapshot()
        )
        flag_definition = snapshot["flags_by_key"].get(key)
        flag_filters = flag_definition.get("filters") if flag_definition else None
        flag_payloads = (
            flag_filters.get("payloads") if isinstance(flag_filters, dict) else None
        )
        # Filters or payloads that are not objects hold no payload.
        if isinstance(flag_payloads, dict):
            # For boolean flags, use lowercase keys ("true" or "false")
            # For multivariate flags, use the variant string as-is
            lookup_value = (
                str(match_value).lower()
                if isinstance(match_value, bool)
                else str(match_value)
            )
            payload = flag_payloads.get(lookup_value, None)
        return payload

    def get_all_flags(
        self,
        distinct_id: ID_TYPES,
        *,
        groups: Optional[Mapping[str, Union[str, int]]] = None,
        person_properties: Optional[Dict[str, Any]] = None,
        group_properties: Optional[Dict[str, Dict[str, Any]]] = None,
        only_evaluate_locally: bool = False,
        disable_geoip: Optional[bool] = None,
        flag_keys_to_evaluate: Optional[list[str]] = None,
        device_id: Optional[str] = None,
        person_property_keys_known_absent: Optional[Iterable[str]] = None,
        group_property_keys_known_absent: Optional[Mapping[str, Iterable[str]]] = None,
    ) -> Optional[dict[str, Union[bool, str]]]:
        """
        Get all feature flags for a user.

        Args:
            distinct_id: The distinct ID of the user.
            groups: A dictionary of group information.
            person_properties: A dictionary of person properties.
            group_properties: A dictionary of group properties.
            only_evaluate_locally: Whether to only evaluate locally.
            disable_geoip: Whether to disable GeoIP for this request.
            flag_keys_to_evaluate: A list of specific flag keys to evaluate. If provided,
                only these flags will be evaluated, improving performance.
            device_id: The device ID for this request.
            person_property_keys_known_absent: Person property keys known to be absent.
                See ``evaluate_flags``.
            group_property_keys_known_absent: Group property keys known to be absent,
                keyed by group type. See ``evaluate_flags``.

        Examples:
            ```python
            posthog.get_all_flags('distinct_id_of_your_user')
            ```

        Category:
            Feature flags
        """
        response = self.get_all_flags_and_payloads(
            distinct_id,
            groups=groups,
            person_properties=person_properties,
            group_properties=group_properties,
            only_evaluate_locally=only_evaluate_locally,
            disable_geoip=disable_geoip,
            flag_keys_to_evaluate=flag_keys_to_evaluate,
            device_id=device_id,
            person_property_keys_known_absent=person_property_keys_known_absent,
            group_property_keys_known_absent=group_property_keys_known_absent,
        )

        return response["featureFlags"]

    def get_all_flags_and_payloads(
        self,
        distinct_id: ID_TYPES,
        *,
        groups: Optional[Mapping[str, Union[str, int]]] = None,
        person_properties: Optional[Dict[str, Any]] = None,
        group_properties: Optional[Dict[str, Dict[str, Any]]] = None,
        only_evaluate_locally: bool = False,
        disable_geoip: Optional[bool] = None,
        flag_keys_to_evaluate: Optional[list[str]] = None,
        device_id: Optional[str] = None,
        person_property_keys_known_absent: Optional[Iterable[str]] = None,
        group_property_keys_known_absent: Optional[Mapping[str, Iterable[str]]] = None,
    ) -> FlagsAndPayloads:
        """
        Get all feature flags and their payloads for a user.

        Args:
            distinct_id: The distinct ID of the user.
            groups: A dictionary of group information.
            person_properties: A dictionary of person properties.
            group_properties: A dictionary of group properties.
            only_evaluate_locally: Whether to only evaluate locally.
            disable_geoip: Whether to disable GeoIP for this request.
            flag_keys_to_evaluate: A list of specific flag keys to evaluate. If provided,
                only these flags will be evaluated, improving performance.
            device_id: The device ID for this request.
            person_property_keys_known_absent: Person property keys known to be absent.
                See ``evaluate_flags``.
            group_property_keys_known_absent: Group property keys known to be absent,
                keyed by group type. See ``evaluate_flags``.

        Examples:
            ```python
            posthog.get_all_flags_and_payloads('distinct_id_of_your_user')
            ```

        Category:
            Feature flags
        """
        person_keys_known_absent, group_keys_known_absent = _validate_known_absent_keys(
            person_property_keys_known_absent, group_property_keys_known_absent
        )
        if self.disabled:
            return {"featureFlags": None, "featureFlagPayloads": None}

        groups = _groups_in_request(groups)
        person_properties, group_properties = (
            self._add_local_person_and_group_properties(
                groups, person_properties, group_properties
            )
        )

        # Resolve device_id from context if not provided
        if device_id is None:
            device_id = get_context_device_id()

        response, fallback_to_flags, _ = self._get_all_flags_and_payloads_locally(
            distinct_id,
            groups=groups,
            person_properties=person_properties,
            group_properties=group_properties,
            flag_keys_to_evaluate=flag_keys_to_evaluate,
            device_id=device_id,
            person_keys_known_absent=person_keys_known_absent,
            group_keys_known_absent=group_keys_known_absent,
        )

        if fallback_to_flags and not only_evaluate_locally:
            try:
                decide_response = self._get_flags_decision(
                    distinct_id,
                    groups=groups,
                    person_properties=person_properties,
                    group_properties=group_properties,
                    disable_geoip=disable_geoip,
                    flag_keys_to_evaluate=flag_keys_to_evaluate,
                    device_id=device_id,
                    person_property_keys_known_absent=person_keys_known_absent,
                    group_property_keys_known_absent=group_keys_known_absent,
                )
                remote_response = to_flags_and_payloads(decide_response)
                # A key the server marked failed keeps its locally computed value
                # and payload. Successful remote records replace local results.
                failed_keys = {
                    key
                    for key, detail in decide_response.get("flags", {}).items()
                    if detail._server_marked_failed
                }
                response = {
                    "featureFlags": {
                        **{
                            k: v
                            for k, v in (response["featureFlags"] or {}).items()
                            if k in failed_keys
                        },
                        **(remote_response["featureFlags"] or {}),
                    },
                    "featureFlagPayloads": {
                        **{
                            k: v
                            for k, v in (response["featureFlagPayloads"] or {}).items()
                            if k in failed_keys
                        },
                        **(remote_response["featureFlagPayloads"] or {}),
                    },
                }
            except Exception as e:
                self.log.exception(
                    f"[FEATURE FLAGS] Unable to get feature flags and payloads: {e}"
                )

        payloads = response.get("featureFlagPayloads")
        if payloads is not None:
            response["featureFlagPayloads"] = {
                key: _parse_flag_payload(payload, decode=False)
                for key, payload in payloads.items()
            }
        return response

    def evaluate_flags(
        self,
        distinct_id: Optional[ID_TYPES] = None,
        *,
        groups: Optional[Mapping[str, Union[str, int]]] = None,
        person_properties: Optional[Dict[str, Any]] = None,
        group_properties: Optional[Dict[str, Dict[str, Any]]] = None,
        only_evaluate_locally: bool = False,
        disable_geoip: Optional[bool] = None,
        flag_keys: Optional[List[str]] = None,
        device_id: Optional[str] = None,
        person_property_keys_known_absent: Optional[Iterable[str]] = None,
        group_property_keys_known_absent: Optional[Mapping[str, Iterable[str]]] = None,
    ) -> FeatureFlagEvaluations:
        """Evaluate all feature flags for a user in a single call and return a
        :class:`FeatureFlagEvaluations` snapshot. Branch on ``.is_enabled()`` /
        ``.get_flag()`` and pass the same snapshot to :meth:`capture` via the
        ``flags`` option so events carry the exact flag values the code branched on.

        Prefer this over repeated ``get_feature_flag()`` calls and over
        ``capture(send_feature_flags=True)`` — it consolidates flag evaluation into
        a single ``/flags`` request per incoming request.

        Local evaluation is transparent: when the poller resolves a flag, the
        snapshot's ``$feature_flag_called`` events are tagged ``locally_evaluated=True``
        and reason ``"Evaluated locally"``.

        Scope which evaluated flags attach to ``capture()`` with these helpers:

        - ``capture(..., flags=flags)`` attaches every evaluated flag in the snapshot.
        - ``capture(..., flags=flags.only_accessed())`` attaches only flags read via ``is_enabled()`` or ``get_flag()`` before that call.
        - ``capture(..., flags=flags.only(["flag-key"]))`` attaches only the listed flag keys.

        Calling ``get_flag_payload()`` doesn't mark a flag accessed or emit
        ``$feature_flag_called``.

        Args:
            distinct_id: The user's distinct ID. If ``None``, falls back to the
                context distinct_id. If still unresolvable, returns an empty snapshot.
            groups: Mapping of group type to group key.
            person_properties: Person properties for conditions not yet ingested or
                overridden locally.
            group_properties: Group properties keyed by group type rather than group key,
                such as ``{"company": {"plan": "enterprise"}}``.
            only_evaluate_locally: If True, never fall back to remote evaluation —
                flags that can't be evaluated locally are omitted from the snapshot and
                listed with a reason in its ``unresolved_flags``.
            disable_geoip: Whether to disable GeoIP lookup.
            flag_keys: Optional list that scopes local evaluation, the underlying
                ``/flags`` request, and the returned snapshot. When omitted or ``None``, all
                flags are evaluated. An empty list returns an empty snapshot without evaluating
                flags. A requested key absent from loaded local definitions is included in one
                remote fallback per ``evaluate_flags`` call unless ``only_evaluate_locally`` is
                True. If the server also does not know the key, it is omitted from the snapshot.
            device_id: Optional device ID override. If not provided, falls back to the
                context device_id (which may be set via tracing headers). Used by
                experience-continuity flags to match users across distinct_id changes.
            person_property_keys_known_absent: Person property keys the caller knows are
                absent for this person. Local evaluation treats a listed key as absent,
                even when ``person_properties`` supplies a value for it: ``is_not_set``
                and the negated operators match, and the other supported operators do
                not, with no remote fallback. An unknown operator or an omitted or null
                condition value still falls back to ``/flags``. A listed
                ``$feature_enrollment/<flag key>`` means not enrolled. Keys starting
                with ``__posthog_person_metadata__`` are ignored.
                Sent to ``/flags`` on remote evaluation. At most 1000 keys, counting
                duplicates; a longer list raises ``ValueError`` and nothing is evaluated.
            group_property_keys_known_absent: Group property keys known to be absent,
                keyed by group type. A key applies only to its own group type. Same
                rules and per-group-type limit as ``person_property_keys_known_absent``.

        Returns:
            A :class:`FeatureFlagEvaluations` snapshot.

        Examples:
            ```python
            flags = posthog.evaluate_flags(
                "user_123",
                person_properties={"plan": "enterprise"},
            )
            if flags.is_enabled("new-dashboard"):
                render_new_dashboard()
            posthog.capture("page_viewed", distinct_id="user_123", flags=flags)
            ```

        Category:
            Feature flags
        """
        host = self._get_feature_flag_evaluations_host()
        person_keys_known_absent, group_keys_known_absent = _validate_known_absent_keys(
            person_property_keys_known_absent, group_property_keys_known_absent
        )

        if distinct_id is None:
            distinct_id = get_context_distinct_id()

        # Resolve device_id from context when not explicitly provided. The context value
        # may be set via tracing headers; the explicit parameter is an override for callers
        # who want to bypass it. Used by the remote /flags request for experience-continuity
        # flag matching.
        if device_id is None:
            device_id = get_context_device_id()

        if not distinct_id or self.disabled:
            # Empty snapshot. The class short-circuits on empty distinct_id so calling
            # is_enabled()/get_flag() on it won't emit events.
            return FeatureFlagEvaluations(host=host, distinct_id="", flags={})

        if flag_keys == []:
            return FeatureFlagEvaluations(
                host=host,
                distinct_id=str(distinct_id),
                flags={},
                groups=groups,
                disable_geoip=disable_geoip,
            )

        groups = _groups_in_request(groups)
        person_properties, group_properties = (
            self._add_local_person_and_group_properties(
                groups,
                person_properties or {},
                group_properties or {},
            )
        )
        requested_keys = set(flag_keys) if flag_keys else None

        records: Dict[str, _EvaluatedFlagRecord] = {}
        request_id: Optional[str] = None
        evaluated_at: Optional[int] = None
        errors_while_computing = False
        quota_limited = False
        locally_evaluated_keys: set[str] = set()
        unresolved: Dict[str, UnresolvedFlagReason] = {}
        local_records: Dict[str, FeatureFlag] = {}
        # Try local evaluation first when the poller has loaded definitions.
        local_result, fallback_to_server, definition_snapshot = (
            self._get_all_flags_and_payloads_locally(
                distinct_id,
                groups=dict(groups),
                person_properties=person_properties,
                group_properties=group_properties,
                flag_keys_to_evaluate=flag_keys,
                device_id=device_id,
                unresolved=unresolved,
                person_keys_known_absent=person_keys_known_absent,
                group_keys_known_absent=group_keys_known_absent,
                records=local_records,
            )
        )

        # Pin local tracking metadata to the definitions used for these values.
        # A successful remote fallback below supplies its own gate instead.
        minimal_flag_called_events = definition_snapshot.get(
            "minimal_flag_called_events", False
        )
        feature_flags_by_key = definition_snapshot["flags_by_key"]
        local_flags = local_result.get("featureFlags") or {}
        local_payloads = local_result.get("featureFlagPayloads") or {}
        if requested_keys and not requested_keys.issubset(local_flags):
            # A requested flag may have been created since the last definitions poll.
            # Ask /flags for the caller's original scope unless this is a local-only call.
            fallback_to_server = True

        for key, value in local_flags.items():
            locally_evaluated_keys.add(key)
            if key in local_records:
                records[key] = _LocalDetailsFlagRecord(local_records[key])
                continue
            flag_def = feature_flags_by_key.get(key) or {}
            records[key] = _LocalFlagRecord(
                key=key,
                enabled=value is not False,
                variant=value if isinstance(value, str) else None,
                payload=_parse_flag_payload(local_payloads.get(key)),
                id=flag_def.get("id"),
                version=flag_def.get("version"),
                reason="Evaluated locally",
                locally_evaluated=True,
                has_experiment=_parse_has_experiment(flag_def.get("has_experiment")),
            )

        # Fall back to remote evaluation for any flags the poller couldn't resolve locally.
        # Use the flags decision path directly so the resulting records carry id/version/reason
        # and fired ``$feature_flag_called`` events match what ``get_feature_flag()`` emits.
        if fallback_to_server and not only_evaluate_locally:
            try:
                response = self._get_flags_decision(
                    distinct_id,
                    groups=groups,
                    person_properties=person_properties,
                    group_properties=group_properties,
                    disable_geoip=disable_geoip,
                    flag_keys_to_evaluate=flag_keys,
                    device_id=device_id,
                    person_property_keys_known_absent=person_keys_known_absent,
                    group_property_keys_known_absent=group_keys_known_absent,
                )
                request_id = response.get("requestId")
                raw_evaluated_at = response.get("evaluatedAt")
                evaluated_at = (
                    raw_evaluated_at if isinstance(raw_evaluated_at, int) else None
                )
                errors_while_computing = bool(
                    response.get("errorsWhileComputingFlags", False)
                )
                minimal_flag_called_events = (
                    response.get("minimalFlagCalledEvents") is True
                )
                for key, detail in response.get("flags", {}).items():
                    if requested_keys is not None and key not in requested_keys:
                        continue
                    if key in locally_evaluated_keys:
                        continue
                    records[key] = _RemoteFlagRecord(detail)
            except QuotaLimitError as e:
                self.log.warning(f"[FEATURE FLAGS] Quota limit exceeded: {e}")
                quota_limited = True
            except Exception as e:
                self.log.exception(
                    f"[FEATURE FLAGS] Unable to evaluate flags remotely: {e}"
                )

        return FeatureFlagEvaluations(
            host=host,
            distinct_id=str(distinct_id),
            flags=records,
            groups=groups,
            disable_geoip=disable_geoip,
            request_id=request_id,
            evaluated_at=evaluated_at,
            errors_while_computing=errors_while_computing,
            quota_limited=quota_limited,
            minimal_flag_called_events=minimal_flag_called_events,
            unresolved_flags={
                key: reason
                for key, reason in unresolved.items()
                if key not in records
                or (
                    isinstance(record := records[key], _RemoteFlagRecord)
                    and record.details._server_marked_failed
                )
            },
        )

    _feature_flag_evaluations_host_cache: Optional[_FeatureFlagEvaluationsHost] = None

    def _get_feature_flag_evaluations_host(self) -> _FeatureFlagEvaluationsHost:
        if self._feature_flag_evaluations_host_cache is None:
            self._feature_flag_evaluations_host_cache = _FeatureFlagEvaluationsHost(
                capture_flag_called_event_if_needed=self._capture_feature_flag_called_if_needed,
                log_warning=lambda message: self.log.warning(message),
            )
        return self._feature_flag_evaluations_host_cache

    def _get_all_flags_and_payloads_locally(
        self,
        distinct_id: ID_TYPES,
        *,
        groups: Mapping[str, Union[str, int]],
        person_properties=None,
        group_properties=None,
        warn_on_unknown_groups=False,
        flag_keys_to_evaluate: Optional[list[str]] = None,
        device_id: Optional[str] = None,
        unresolved: Optional[Dict[str, UnresolvedFlagReason]] = None,
        person_keys_known_absent: Optional[list[str]] = None,
        group_keys_known_absent: Optional[dict[str, list[str]]] = None,
        records: Optional[Dict[str, FeatureFlag]] = None,
    ) -> tuple[FlagsAndPayloads, bool, _LocalEvaluationSnapshot]:
        """Evaluate the loaded flags. ``unresolved`` receives the reason of each flag
        left without a value, and ``records`` the record of each config version 2 flag.
        """
        self._load_feature_flags_for_read()

        flags: dict[str, FlagValue] = {}
        payloads: dict[str, str] = {}
        fallback_to_flags = False
        snapshot = self._local_evaluation_snapshot()
        # If loading in previous line failed
        if snapshot["flags"]:
            person_properties, group_properties = self._properties_for_local_evaluation(
                distinct_id,
                person_properties,
                group_properties,
                snapshot,
                person_keys_known_absent,
                group_keys_known_absent,
            )
            # Filter flags based on flag_keys_to_evaluate if provided
            flags_to_process = snapshot["flags"]
            if flag_keys_to_evaluate:
                flag_keys_set = set(flag_keys_to_evaluate)
                flags_to_process = [
                    flag for flag in snapshot["flags"] if flag["key"] in flag_keys_set
                ]

            evaluation_context = _FlagEvaluationContext(
                distinct_id,
                groups or {},
                person_properties,
                group_properties,
                snapshot["group_type_mapping"],
                device_id,
            )
            for flag in flags_to_process:
                try:
                    value = self._compute_flag_with_context(
                        flag, evaluation_context, snapshot, warn_on_unknown_groups
                    )
                    if isinstance(value, FeatureFlag):
                        # A config version 2 record renders as a remote one does.
                        if records is not None:
                            records[flag["key"]] = value
                        flags[flag["key"]] = value.get_value()
                        matched_payload = (
                            value.metadata.payload if value.enabled else None
                        )
                    else:
                        if records is not None:
                            # A later definition with the same key replaces the record.
                            records.pop(flag["key"], None)
                        flags[flag["key"]] = value
                        matched_payload = self._compute_payload_locally(
                            flag["key"],
                            value,
                            _definition_snapshot=snapshot,
                        )
                    if matched_payload is not None:
                        payloads[flag["key"]] = matched_payload
                except (InconclusiveMatchError, RequiresServerEvaluation) as e:
                    # No need to log this, since it's just telling us to fall back to `/flags`
                    fallback_to_flags = True
                    if unresolved is not None:
                        unresolved[flag["key"]] = e.reason
                except Exception as e:
                    self.log.exception(
                        f"[FEATURE FLAGS] Error while computing variant and payload: {e}"
                    )
                    fallback_to_flags = True
        else:
            fallback_to_flags = True

        return (
            {
                "featureFlags": flags,
                "featureFlagPayloads": payloads,
            },
            fallback_to_flags,
            snapshot,
        )

    def _initialize_flag_cache(self, cache_url):
        """Initialize feature flag cache for graceful degradation during service outages.

        When enabled, the cache stores flag evaluation results and serves them as fallback
        when the PostHog API is unavailable. This ensures your application continues to
        receive flag values even during outages.

        Args:
            cache_url: Cache configuration URL. Examples:
                - None: Disable caching
                - "memory://local/?ttl=300&size=10000": Memory cache with TTL and size
                - "redis://localhost:6379/0/?ttl=300": Redis cache with TTL
                - "redis://username:password@host:port/?ttl=300": Redis with auth
                - "rediss://username:password@host:port/?ttl=300": Redis over TLS

        Example usage:
            # Memory cache
            client = Client(
                "your-api-key",
                flag_fallback_cache_url="memory://local/?ttl=300&size=10000"
            )

            # Redis cache
            client = Client(
                "your-api-key",
                flag_fallback_cache_url="redis://localhost:6379/0/?ttl=300"
            )

            # Normal evaluation - cache is populated
            flag_value = client.get_feature_flag("my-flag", "user123")

            # During API outage - returns cached value instead of None
            flag_value = client.get_feature_flag("my-flag", "user123")  # Uses cache
        """
        if not cache_url:
            return None

        from urllib.parse import parse_qs, urlparse

        try:
            parsed = urlparse(cache_url)
            scheme = parsed.scheme.lower()
            query_params = parse_qs(parsed.query)
            ttl = int(query_params.get("ttl", [300])[0])

            if scheme == "memory":
                size = int(query_params.get("size", [10000])[0])
                return FlagCache(size, ttl)

            elif scheme in ("redis", "rediss"):
                try:
                    # Not worth importing redis if we're not using it
                    import redis

                    redis_url = f"{parsed.scheme}://"
                    if parsed.username or parsed.password:
                        redis_url += f"{parsed.username or ''}:{parsed.password or ''}@"
                    host = parsed.hostname or "localhost"
                    if ":" in host:
                        host = f"[{host}]"
                    redis_url += f"{host}:{parsed.port or 6379}"
                    if parsed.path:
                        redis_url += parsed.path

                    client = redis.from_url(redis_url)

                    # Test connection before using it
                    client.ping()

                    return RedisFlagCache(client, default_ttl=ttl)

                except ImportError:
                    self.log.warning(
                        "[FEATURE FLAGS] Redis not available, flag caching disabled"
                    )
                    return None
                except Exception as e:
                    self.log.warning(
                        f"[FEATURE FLAGS] Redis connection failed: {e}, flag caching disabled"
                    )
                    return None
            else:
                raise ValueError(
                    f"Unknown cache URL scheme: {scheme}. Supported schemes: memory, redis, rediss"
                )

        except Exception as e:
            self.log.warning(
                f"[FEATURE FLAGS] Failed to parse cache URL '{cache_url}': {e}"
            )
            return None

    def feature_flag_definitions(self):
        """
        Return feature flag definitions loaded for local evaluation.

        Returns:
            The currently loaded feature flag definitions, or ``None`` before
            local evaluation has loaded definitions.

        Category:
            Feature flags
        """
        return self.feature_flags

    def get_feature_flag_evaluation_runtime(
        self, key: str
    ) -> Optional[FeatureFlagEvaluationRuntime]:
        """
        Return where a locally loaded feature flag is meant to be evaluated.

        Args:
            key: The feature flag key.

        Returns:
            The flag's evaluation runtime, or ``None`` when local evaluation has
            not loaded a definition for this key. A definition that carries no
            runtime reports ``FeatureFlagEvaluationRuntime.ALL``, the default
            PostHog applies.

        Examples:
            ```python
            from posthog import FeatureFlagEvaluationRuntime

            runtime = posthog.get_feature_flag_evaluation_runtime("my-flag")
            if runtime is FeatureFlagEvaluationRuntime.SERVER:
                ...
            ```

        Category:
            Feature flags
        """
        definition = (self.feature_flags_by_key or {}).get(key)
        if definition is None:
            return None
        return FeatureFlagEvaluationRuntime.from_value(
            definition.get("evaluation_runtime")
        )

    def get_feature_flag_keys_by_evaluation_runtime(
        self, evaluation_runtime: Union[FeatureFlagEvaluationRuntime, str]
    ) -> list[str]:
        """
        Return the keys of locally loaded flags that a runtime can evaluate.

        A flag set to ``FeatureFlagEvaluationRuntime.ALL`` suits either runtime,
        so it is returned for ``CLIENT`` and for ``SERVER``, and asking for
        ``ALL`` returns every loaded flag. Use this to decide which flags to hand
        to a browser when a backend serves flags to its own frontend.

        Args:
            evaluation_runtime: The runtime to match, as a
                ``FeatureFlagEvaluationRuntime`` or its string value.

        Returns:
            The matching flag keys, in the order local evaluation loaded them.
            Empty when no definitions are loaded.

        Examples:
            ```python
            from posthog import FeatureFlagEvaluationRuntime

            client_keys = posthog.get_feature_flag_keys_by_evaluation_runtime(
                FeatureFlagEvaluationRuntime.CLIENT
            )
            ```

        Category:
            Feature flags
        """
        wanted = FeatureFlagEvaluationRuntime(evaluation_runtime)
        return [
            key
            for key, definition in (self.feature_flags_by_key or {}).items()
            if FeatureFlagEvaluationRuntime.from_value(
                definition.get("evaluation_runtime")
            ).matches(wanted)
        ]

    def _properties_for_local_evaluation(
        self,
        distinct_id,
        person_properties,
        group_properties,
        snapshot: _LocalEvaluationSnapshot,
        person_property_keys_known_absent=None,
        group_property_keys_known_absent=None,
    ):
        """Mark listed keys with the group types of the definitions that evaluate them."""
        local_person_properties = dict(person_properties or {})
        local_person_properties.setdefault("distinct_id", distinct_id)
        if (
            not person_property_keys_known_absent
            and not group_property_keys_known_absent
        ):
            return local_person_properties, group_properties or {}
        return _mark_known_absent_properties(
            local_person_properties,
            group_properties or {},
            person_property_keys_known_absent,
            group_property_keys_known_absent,
            snapshot["group_type_mapping"],
        )

    def _add_local_person_and_group_properties(
        self, groups, person_properties, group_properties
    ):
        person_properties = person_properties or {}

        # Keep the properties of a group type without a key: a filter of that group
        # type reads them, and the flags service needs them for group context.
        all_group_properties = (
            {
                group_name: dict(properties)
                for group_name, properties in group_properties.items()
                if properties is not None
            }
            if group_properties
            else {}
        )
        if groups:
            for group_name in groups:
                all_group_properties[group_name] = {
                    "$group_key": groups[group_name],
                    **((group_properties or {}).get(group_name) or {}),
                }

        return person_properties, all_group_properties


def _groups_in_request(groups: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """The groups as a request carries them. A flag read resolves them once, so that
    all its parts use the same key."""
    return {name: _group_key_in_request(key) for name, key in (groups or {}).items()}


def _group_key_in_request(key: Any) -> Any:
    """The JSON value of a key, such as the text of a ``UUID``."""
    if key is None or type(key) in (str, int, float, bool):
        return key
    try:
        return json.loads(json.dumps(key, cls=_DatetimeSerializer))
    except Exception:
        # A request can't carry this key, so it stays as it is.
        return key


def stringify_id(val):
    if val is None:
        return None
    if isinstance(val, str):
        return val
    return str(val)
