import json
import logging
import numbers
import os
import re
import threading
import time
from collections import defaultdict, deque
from dataclasses import asdict, is_dataclass
from datetime import date, datetime, timezone, timedelta
from decimal import Decimal
from functools import lru_cache
from typing import Any, Optional, Union
from uuid import UUID
import sys
import platform
import distro  # For Linux OS detection

from .types import FeatureFlagResult as _FeatureFlagResult

log = logging.getLogger("posthog")


def is_naive(dt: datetime) -> bool:
    """Determines if a given datetime.datetime is naive."""
    return dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None


def total_seconds(delta: timedelta) -> float:
    """Return the total number of seconds contained in the duration."""
    # http://stackoverflow.com/questions/3694835/python-2-6-5-divide-timedelta-with-timedelta
    return (delta.microseconds + (delta.seconds + delta.days * 24 * 3600) * 1e6) / 1e6


def guess_timezone(dt: datetime) -> datetime:
    """Convert a datetime to UTC, guessing the timezone for naive values."""
    if is_naive(dt):
        # attempts to guess the datetime.datetime.now() local timezone
        # case, and then defaults to utc
        delta = total_seconds(datetime.now() - dt)
        if 0 <= delta < 5:
            # this was created using datetime.datetime.now(),
            # so use the current system local timezone
            # Equivalent to converting the naive value directly because this path
            # only handles values created in the current local timezone.
            dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
        else:
            # at this point, the best we can do is guess UTC
            dt = dt.replace(tzinfo=timezone.utc)

    return dt.astimezone(timezone.utc)


def _uuid7() -> UUID:
    """Return a time-ordered version 7 UUID (RFC 9562).

    Capture generates v7 server-side when a client omits the uuid, so
    SDK-generated event uuids sort the same way.
    """
    unix_ms = time.time_ns() // 1_000_000
    # Python 3.10 requires the byte order; from 3.11 "big" is the default.
    random_bits = int.from_bytes(os.urandom(10), "big")  # pragma: no mutate
    value = ((unix_ms & ((1 << 48) - 1)) << 80) | random_bits
    value = (value & ~(0xF << 76)) | (0x7 << 76)
    value = (value & ~(0x3 << 62)) | (0x2 << 62)
    return UUID(int=value)


def _rfc3339_timestamp(dt: datetime) -> str:
    """Format an aware datetime as a UTC RFC 3339 string for the capture wire.

    The fraction is always six digits, even when zero, because plain
    ``isoformat()`` drops it for whole seconds.
    """
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _normalize_timestamp(timestamp: Union[datetime, str]) -> str:
    """Normalize a datetime or parseable ISO datetime string to UTC."""
    parsed_timestamp: datetime
    if isinstance(timestamp, str):
        if re.fullmatch(r"\d{4}-?\d{2}-?\d{2}", timestamp):
            raise ValueError(
                f"Invalid timestamp {timestamp!r}. Expected an ISO 8601 datetime string."
            )
        try:
            # Python 3.10 needs the replacements; on 3.11+ fromisoformat accepts Z
            # and compact UTC offsets such as +0530.
            normalized_timestamp = timestamp.replace("Z", "+00:00")
            normalized_timestamp = re.sub(
                r"([+-]\d{2})(\d{2})$", r"\1:\2", normalized_timestamp
            )
            parsed_timestamp = datetime.fromisoformat(normalized_timestamp)
        except ValueError:
            raise ValueError(
                f"Invalid timestamp {timestamp!r}. Expected an ISO 8601 datetime string."
            ) from None
    elif isinstance(timestamp, datetime):
        parsed_timestamp = timestamp
    else:
        raise ValueError(
            f"Invalid timestamp of type {type(timestamp).__name__}. "
            "Expected a datetime or an ISO 8601 datetime string."
        )
    return _rfc3339_timestamp(guess_timezone(parsed_timestamp))


def remove_trailing_slash(host: str) -> str:
    if host.endswith("/"):
        return host[:-1]
    return host


def clean(item):
    if isinstance(item, numbers.Number):
        return _clean_number(item)
    if isinstance(item, UUID):
        return str(item)
    if isinstance(item, (str, datetime, date, type(None))):
        return item
    if isinstance(item, (set, frozenset, list, tuple, deque)):
        return _clean_list(item)

    dumped = _clean_pydantic_model(item)
    if isinstance(dumped, dict):
        return _clean_dict(dumped)
    # Pydantic v2 RootModel can dump to a scalar or collection. Apply the
    # same conversions as for a regular property without dumping it again.
    if dumped is not item:
        return _clean_dumped_value(dumped)
    return _clean_fallback(item)


def _clean_dumped_value(item):
    if isinstance(item, numbers.Number):
        return _clean_number(item)
    if isinstance(item, UUID):
        return str(item)
    if isinstance(item, (str, datetime, date, type(None))):
        return item
    if isinstance(item, (set, frozenset, list, tuple, deque)):
        return _clean_list(item)
    return _clean_fallback(item)


def _clean_fallback(item):
    if is_dataclass(item) and not isinstance(item, type):
        return _clean_dataclass(item)
    return _coerce_unicode(item)


def _clean_number(item):
    if isinstance(item, (int, float)):
        return item
    # json writes only int and float, so other real numbers (numpy.int64,
    # numpy.float32, Fraction) are converted rather than costing the whole event.
    if isinstance(item, numbers.Integral):
        return int(item)
    if isinstance(item, (Decimal, numbers.Real)):
        try:
            return float(item)
        except OverflowError:
            # Beyond float range (e.g. a huge Fraction): non-finite, which
            # the encoder writes as null, as for a huge Decimal. Raising
            # here would propagate out of capture and lose the event.
            try:
                return float("-inf") if item < 0 else float("inf")
            except TypeError:
                # A numbers.Real registered without ordering: no sign to
                # preserve, so send null like other unserializable values.
                return None
    # Remaining numbers are complex, which json cannot write at all. Send null, as for
    # other unserializable values, rather than lose the event.
    return None


def _clean_pydantic_model(item):
    # Pydantic model
    try:
        # v2+
        model_dump = getattr(item, "model_dump", None)
        if callable(model_dump):
            return model_dump()
        # v1
        dict_method = getattr(item, "dict", None)
        if callable(dict_method):
            return dict_method()
    except TypeError as e:
        log.debug(f"Could not serialize Pydantic-like model: {e}")
    return item


def _clean_list(list_):
    return [clean(item) for item in list_]


_warned_reasons: set[str] = set()
_warned_reasons_lock = threading.Lock()


def _warn_once(logger: logging.Logger, reason: str, message: str, *args: Any) -> None:
    """Log `message` the first time `reason` occurs in this process, then stay silent.

    For drops caused by caller input, which can repeat at event rate.
    """
    with _warned_reasons_lock:
        if reason in _warned_reasons:
            return
        _warned_reasons.add(reason)
    logger.warning(message, *args)


def _is_personal_api_key(api_key: str) -> bool:
    """A personal API key (phx_...) is never a project API key; capture rejects it."""
    return api_key.startswith("phx_")


def _invalid_event_name_reason(event: Any) -> Optional[str]:
    """Why capture would reject `event` as an event name, or None if it is valid."""
    if event is None:
        return "missing"
    if not isinstance(event, str):
        return "non-string"
    if not event:
        return "empty"
    return None


def _drop_invalid_event_name(logger: logging.Logger, msg: dict) -> bool:
    """True when `msg` has an event name capture would reject; logs once per reason."""
    reason = _invalid_event_name_reason(msg.get("event"))
    if reason is None:
        return False
    _warn_once(
        logger,
        f"event_name_{reason}",  # pragma: no mutate
        "Dropping an event with a %s name: event names must be non-empty strings. "
        "Later events dropped for the same reason are not logged.",
        reason,
    )
    return True


def _log_before_send_error(
    logger: logging.Logger, event_name: Any, error: Exception
) -> None:
    """Log a raising before_send hook without its message, which can hold event data."""
    logger.error(
        "Error in before_send callback for event %s (%s), dropping the event",
        event_name,
        type(error).__name__,
    )
    logger.debug("before_send callback traceback", exc_info=error)


def _log_before_send_bad_return(
    logger: logging.Logger, event_name: Any, result: Any
) -> None:
    logger.error(
        "before_send must return a dict or None, not %s, dropping event %s",
        type(result).__name__,
        event_name,
    )


def _drop_invalid_distinct_id(logger: logging.Logger, msg: dict) -> bool:
    """True when `msg` has no string distinct_id; logs once per reason.

    Runs after before_send, which may set any value; the SDK never converts it there.
    """
    distinct_id = msg.get("distinct_id")
    if isinstance(distinct_id, str):
        return False
    reason = "missing" if distinct_id is None else "non-string"
    _warn_once(
        logger,
        f"distinct_id_{reason}",  # pragma: no mutate
        "Dropping an event with a %s distinct_id: distinct IDs must be strings. "
        "Later events dropped for the same reason are not logged.",
        reason,
    )
    return True


# json.dumps writes a high-low pair as two escapes that decode to one character, so only an unpaired surrogate breaks.
_LONE_SURROGATE = re.compile(
    r"[\ud800-\udbff](?![\udc00-\udfff])|(?<![\ud800-\udbff])[\udc00-\udfff]"
)


def _has_lone_surrogate(value: Any) -> bool:
    return (
        isinstance(value, str)
        and not value.isascii()
        and _LONE_SURROGATE.search(value) is not None
    )


def _drop_ill_formed_ids(logger: logging.Logger, msg: dict) -> bool:
    """True when the name or an ID of `msg` holds a lone surrogate, which capture rejects; logs once.

    An ID is never repaired, because two broken IDs could become one.
    """
    properties = msg.get("properties")
    if not isinstance(properties, dict):
        properties = {}
    if not (
        _has_lone_surrogate(msg.get("event"))
        or _has_lone_surrogate(msg.get("distinct_id"))
        or _has_lone_surrogate(properties.get("$session_id"))
        or _has_lone_surrogate(properties.get("$window_id"))
    ):
        return False
    _warn_once(
        logger,
        "ill_formed_ids",  # pragma: no mutate
        "Dropping an event whose name, distinct_id, $session_id or $window_id is not valid Unicode "
        "(it holds a lone surrogate). Later events dropped for the same reason are not logged.",
    )
    return True


def _drop_unsendable_event(logger: logging.Logger, msg: dict) -> bool:
    """True when capture would reject `msg` for its name or IDs; logs each reason once."""
    return (
        _drop_invalid_event_name(logger, msg)
        or _drop_invalid_distinct_id(logger, msg)
        or _drop_ill_formed_ids(logger, msg)
    )


# The key types json.dumps can write; it converts the non-string ones to strings.
_JSON_KEY_TYPES = (str, int, float, bool, type(None))


def _clean_dict(dict_):
    data = {}
    for k, v in dict_.items():
        # Drop only a key json cannot write, so one bad key never costs the event.
        if not isinstance(k, _JSON_KEY_TYPES):
            continue
        try:
            data[k] = clean(v)
        except TypeError:
            log.warning(
                'Dictionary value for key "%s" of type %s is not JSON serializable, dropping it.',
                k,
                type(v),
            )
    return data


def _clean_dataclass(dataclass_):
    data = asdict(dataclass_)
    data = _clean_dict(data)
    return data


def _coerce_unicode(cmplx: Any) -> Optional[str]:
    """
    In theory, this method is only called
    after many isinstance checks are carried out in `utils.clean`.
    When we supported Python 2 it was safe to call `decode` on a `str`
    but in Python 3 that will throw.
    So, we check if the input is bytes and only call `decode` in that case.

    Previously we would always call `decode` on the input
    That would throw an error.
    Then we would call `decode` on the stringified error
    That would throw an error.
    And then we would return `None`

    To avoid a breaking change, we can maintain the behavior
    that anything which did not have `decode` in Python 2
    returns None.
    """
    item = None
    try:
        if isinstance(cmplx, bytes):
            item = cmplx.decode("utf-8", "strict")
        elif isinstance(cmplx, str):
            item = cmplx
    except Exception as exception:
        item = ":".join(map(str, exception.args))
        log.warning("Error decoding: %s", item)
        return None

    return item


def is_valid_regex(value) -> bool:
    try:
        re.compile(value)
        return True
    except re.error:
        return False


class SizeLimitedDict(defaultdict):
    """A ``defaultdict`` that evicts its oldest entries once it reaches ``max_size``.

    Eviction is incremental: inserting a new key past capacity removes only the
    least-recently-inserted key, never the whole mapping. This matters for the
    ``$feature_flag_called`` dedupe tracker, whose only bound this is — wiping every
    entry under capacity pressure would let the next flag read for every previously
    seen ``distinct_id`` re-emit an event it had already deduped.
    """

    def __init__(self, max_size, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.max_size = max_size

    def __setitem__(self, key, value):
        if key not in self:
            # dicts iterate in insertion order, so the first key is the oldest one.
            while self and len(self) >= self.max_size:
                del self[next(iter(self))]

        super().__setitem__(key, value)


CACHE_MAX_SIZE = 10000
CACHE_TTL = 300
CACHE_STALE_TTL = 3600
CACHE_KEY_PREFIX = "posthog:flags:"
_FEATURE_FLAG_RESULT_TYPE = "FeatureFlagResult"
_FEATURE_FLAG_RESULT_SCHEMA_VERSION = 1
_KNOWN_ABSENT_LISTING = "known_absent"


class FlagCacheEntry:
    def __init__(self, flag_result, flag_definition_version, timestamp=None):
        self.flag_result = flag_result
        self.flag_definition_version = flag_definition_version
        self.timestamp = timestamp or time.time()
        self._snapshot_fingerprint: Optional[str] = None
        self._is_remote = False
        # Digest of the known-absent listing the result was evaluated with.
        # None means an unlisted evaluation.
        self._listing_digest: Optional[str] = None

    def is_valid(self, current_time, ttl, current_flag_version):
        time_valid = (current_time - self.timestamp) < ttl
        version_valid = self.flag_definition_version == current_flag_version
        return time_valid and version_valid

    def is_stale_but_usable(self, current_time, max_stale_age=CACHE_STALE_TTL):
        return (current_time - self.timestamp) < max_stale_age


class FlagCache:
    def __init__(self, max_size=CACHE_MAX_SIZE, default_ttl=CACHE_TTL):
        self.cache = {}  # distinct_id -> {flag_key: FlagCacheEntry}
        self.access_times = {}  # distinct_id -> last_access_time
        self.max_size = max_size
        self.default_ttl = default_ttl
        self._minimum_version = None
        self._write_lock = threading.Lock()

    def _set_cached_remote_flag(
        self,
        distinct_id,
        flag_key,
        flag_result,
        flag_definition_version,
        listing_digest=None,
    ):
        self._set_cached_flag(
            distinct_id,
            flag_key,
            flag_result,
            flag_definition_version,
            listing_digest=listing_digest,
        )

    def _advance_generation(self, version, fingerprint=None):
        # Client generations only move forward. Standalone cache invalidation
        # retains its existing exact-version deletion semantics.
        self._minimum_version = version

    def _is_version_current(self, version):
        return self._minimum_version is None or version >= self._minimum_version

    @staticmethod
    def _entry_key(flag_key, listing_digest):
        # Listed results share one slot per user and flag, so a new listing
        # replaces the old one. A tuple key never equals a string flag key,
        # so a listed write never replaces the unlisted fallback.
        if listing_digest is None:
            return flag_key
        return (flag_key, _KNOWN_ABSENT_LISTING)

    def get_cached_flag(self, distinct_id, flag_key, current_flag_version):
        current_time = time.time()

        user_flags = self.cache.get(distinct_id)
        if user_flags is None:
            return None

        entry = user_flags.get(flag_key)
        if entry is None:
            return None

        if self._is_version_current(entry.flag_definition_version) and entry.is_valid(
            current_time, self.default_ttl, current_flag_version
        ):
            self.access_times[distinct_id] = current_time
            return entry.flag_result

        return None

    def get_stale_cached_flag(self, distinct_id, flag_key, max_stale_age=None):
        return self._get_stale_cached_flag(
            distinct_id, flag_key, max_stale_age=max_stale_age
        )

    def _get_stale_cached_flag(
        self, distinct_id, flag_key, max_stale_age=None, listing_digest=None
    ):
        if max_stale_age is None:
            max_stale_age = CACHE_STALE_TTL

        current_time = time.time()

        user_flags = self.cache.get(distinct_id)
        if user_flags is None:
            return None

        entry = user_flags.get(self._entry_key(flag_key, listing_digest))
        if entry is None or entry._listing_digest != listing_digest:
            return None

        if self._is_version_current(
            entry.flag_definition_version
        ) and entry.is_stale_but_usable(current_time, max_stale_age):
            return entry.flag_result

        return None

    def set_cached_flag(
        self, distinct_id, flag_key, flag_result, flag_definition_version
    ):
        self._set_cached_flag(
            distinct_id, flag_key, flag_result, flag_definition_version
        )

    def _set_cached_flag(
        self,
        distinct_id,
        flag_key,
        flag_result,
        flag_definition_version,
        listing_digest=None,
    ):
        with self._write_lock:
            if not self._is_version_current(flag_definition_version):
                return
            current_time = time.time()

            # Initialize new users, evicting LRU users if we're at capacity.
            if distinct_id not in self.cache:
                if len(self.cache) >= self.max_size:
                    self._evict_lru()
                self.cache[distinct_id] = {}

            # Prune invalidated flags for reused users, not only on LRU eviction.
            self.cache[distinct_id] = {
                key: entry
                for key, entry in self.cache[distinct_id].items()
                if self._is_version_current(entry.flag_definition_version)
            }

            entry = FlagCacheEntry(flag_result, flag_definition_version)
            entry._listing_digest = listing_digest
            self.cache[distinct_id][self._entry_key(flag_key, listing_digest)] = entry
            self.access_times[distinct_id] = current_time

    def invalidate_version(self, old_version):
        users_to_remove = [
            distinct_id
            for distinct_id, user_flags in self.cache.items()
            if self._remove_flags_with_version(user_flags, old_version)
        ]

        # Clean up empty users
        for distinct_id in users_to_remove:
            self._remove_user(distinct_id)

    def _remove_flags_with_version(self, user_flags, old_version):
        flags_to_remove = [
            flag_key
            for flag_key, entry in user_flags.items()
            if entry.flag_definition_version == old_version
        ]

        # Remove invalidated flags
        for flag_key in flags_to_remove:
            del user_flags[flag_key]

        # Remove user entirely if no flags remain
        return not user_flags

    def _remove_user(self, distinct_id):
        self.cache.pop(distinct_id, None)
        self.access_times.pop(distinct_id, None)

    def _evict_lru(self):
        if not self.access_times:
            return

        # Remove 20% of least recently used entries
        sorted_users = sorted(self.access_times.items(), key=lambda x: x[1])
        to_remove = max(1, len(sorted_users) // 5)

        for distinct_id, _ in sorted_users[:to_remove]:
            if distinct_id in self.cache:
                del self.cache[distinct_id]
            if distinct_id in self.access_times:
                del self.access_times[distinct_id]

    def clear(self):
        self.cache.clear()
        self.access_times.clear()


class RedisFlagCache:
    def __init__(
        self,
        redis_client,
        default_ttl=CACHE_TTL,
        stale_ttl=CACHE_STALE_TTL,
        key_prefix=CACHE_KEY_PREFIX,
    ):
        self.redis = redis_client
        self.default_ttl = default_ttl
        self.stale_ttl = stale_ttl
        self.key_prefix = key_prefix
        self.version_key = f"{key_prefix}version"
        self._listed_key_prefix = f"{key_prefix}__{_KNOWN_ABSENT_LISTING}__:"
        self._snapshot = None
        self._minimum_version = None
        self._write_lock = threading.Lock()

    def _advance_generation(self, version, fingerprint=None):
        # No Redis I/O or write lock here: publication must never wait for Redis.
        self._minimum_version = version
        if fingerprint is not None:
            self._snapshot = (version, fingerprint)

    def _is_entry_current(self, entry):
        snapshot = self._snapshot
        if snapshot is not None:
            # A worker starting during an outage has no local snapshot to verify.
            # Only explicitly remote results may cross that provenance boundary.
            if snapshot[1].startswith("remote-only:") and entry._is_remote:
                return True
            return bool(snapshot[1]) and entry._snapshot_fingerprint == snapshot[1]
        return self._is_version_current(entry.flag_definition_version)

    def _is_version_current(self, version):
        return self._minimum_version is None or version >= self._minimum_version

    def _get_cache_key(self, distinct_id, flag_key, listing_digest=None):
        if listing_digest is None:
            return f"{self.key_prefix}{distinct_id}:{flag_key}"
        # One listed slot per user and flag: a new listing replaces the old one.
        return f"{self._listed_key_prefix}{distinct_id}:{flag_key}"

    def _key_patterns(self):
        return [f"{self.key_prefix}*"]

    def _serialize_entry(
        self,
        flag_result,
        flag_definition_version,
        timestamp=None,
        fingerprint=None,
        is_remote=False,
        listing_digest=None,
    ):
        if timestamp is None:
            timestamp = time.time()

        # Use clean to make flag_result JSON-serializable for cross-platform compatibility
        serialized_result = clean(flag_result)

        # A listed key can equal an unlisted one for a crafted distinct_id. SDK
        # versions that ignore the listing digest read only "flag_result" and treat
        # a missing one as a cache miss, so they never serve a listed result.
        result_field = "flag_result" if listing_digest is None else "listed_flag_result"
        entry = {
            result_field: serialized_result,
            "flag_version": flag_definition_version,
            "timestamp": timestamp,
        }
        if fingerprint is not None:
            entry["snapshot_fingerprint"] = fingerprint
        if is_remote:
            entry["evaluation_source"] = "remote"
        if listing_digest is not None:
            entry["known_absent_listing_digest"] = listing_digest
        if isinstance(flag_result, _FeatureFlagResult):
            # Additive metadata keeps the existing entry shape readable by older SDKs.
            entry["flag_result_type"] = _FEATURE_FLAG_RESULT_TYPE
            entry["flag_result_schema_version"] = _FEATURE_FLAG_RESULT_SCHEMA_VERSION
        return json.dumps(entry)

    def _deserialize_entry(self, data):
        try:
            entry = json.loads(data)
            listing_digest = entry.get("known_absent_listing_digest")
            flag_result = entry[
                "flag_result" if listing_digest is None else "listed_flag_result"
            ]
            if entry.get("flag_result_type") == _FEATURE_FLAG_RESULT_TYPE:
                if (
                    entry.get("flag_result_schema_version")
                    != _FEATURE_FLAG_RESULT_SCHEMA_VERSION
                ):
                    return None
                flag_result = _FeatureFlagResult(**flag_result)
            result = FlagCacheEntry(
                flag_result=flag_result,
                flag_definition_version=entry["flag_version"],
                timestamp=entry["timestamp"],
            )
            result._snapshot_fingerprint = entry.get("snapshot_fingerprint")
            result._is_remote = entry.get("evaluation_source") == "remote"
            result._listing_digest = listing_digest
            return result
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            # If deserialization fails, treat as cache miss
            return None

    def get_cached_flag(self, distinct_id, flag_key, current_flag_version):
        try:
            cache_key = self._get_cache_key(distinct_id, flag_key)
            data = self.redis.get(cache_key)

            if data:
                entry = self._deserialize_entry(data)
                if (
                    entry
                    and entry._listing_digest is None
                    and self._is_entry_current(entry)
                ):
                    if self._snapshot is not None:
                        valid = current_flag_version == self._snapshot[
                            0
                        ] and entry.is_stale_but_usable(time.time(), self.default_ttl)
                    else:
                        valid = entry.is_valid(
                            time.time(), self.default_ttl, current_flag_version
                        )
                    if valid:
                        return entry.flag_result

            return None
        except Exception:
            # Redis error - return None to fall back to normal evaluation
            return None

    def get_stale_cached_flag(self, distinct_id, flag_key, max_stale_age=None):
        return self._get_stale_cached_flag(
            distinct_id, flag_key, max_stale_age=max_stale_age
        )

    def _get_stale_cached_flag(
        self, distinct_id, flag_key, max_stale_age=None, listing_digest=None
    ):
        try:
            if max_stale_age is None:
                max_stale_age = self.stale_ttl

            cache_key = self._get_cache_key(distinct_id, flag_key, listing_digest)
            data = self.redis.get(cache_key)

            if data:
                entry = self._deserialize_entry(data)
                if (
                    entry
                    and entry._listing_digest == listing_digest
                    and self._is_entry_current(entry)
                    and entry.is_stale_but_usable(time.time(), max_stale_age)
                ):
                    return entry.flag_result

            return None
        except Exception:
            # Redis error - return None
            return None

    def set_cached_flag(
        self, distinct_id, flag_key, flag_result, flag_definition_version
    ):
        self._set_cached_flag(
            distinct_id, flag_key, flag_result, flag_definition_version
        )

    def _set_cached_remote_flag(
        self,
        distinct_id,
        flag_key,
        flag_result,
        flag_definition_version,
        listing_digest=None,
    ):
        self._set_cached_flag(
            distinct_id,
            flag_key,
            flag_result,
            flag_definition_version,
            is_remote=True,
            listing_digest=listing_digest,
        )

    def _set_cached_flag(
        self,
        distinct_id,
        flag_key,
        flag_result,
        flag_definition_version,
        is_remote=False,
        listing_digest=None,
    ):
        try:
            cache_key = self._get_cache_key(distinct_id, flag_key, listing_digest)
            # Capture provenance before any blocking work. Never stamp an old
            # evaluation with the fingerprint installed by a concurrent refresh.
            snapshot = self._snapshot
            fingerprint = None
            if snapshot is not None:
                if flag_definition_version != snapshot[0] or not snapshot[1]:
                    return
                fingerprint = snapshot[1]
            serialized_entry = self._serialize_entry(
                flag_result,
                flag_definition_version,
                fingerprint=fingerprint,
                is_remote=is_remote,
                listing_digest=listing_digest,
            )

            # Serialize writes so an old in-flight SETEX cannot overwrite a newer
            # result. Publication advances the fence without taking this lock.
            with self._write_lock:
                if not self._is_version_current(flag_definition_version):
                    return
                # Late writes keep their original fingerprint, so workers with
                # different loaded definitions cannot accept them.
                self.redis.setex(cache_key, self.stale_ttl, serialized_entry)
                self.redis.set(self.version_key, flag_definition_version)

        except Exception:
            # Redis error - silently fail, don't break flag evaluation
            pass

    def invalidate_version(self, old_version):
        try:
            # For Redis, scan for keys with old version and delete them. This could
            # be expensive with many keys, but it's necessary for correctness.
            for pattern in self._key_patterns():
                cursor = 0
                while True:
                    cursor, keys = self.redis.scan(cursor, match=pattern, count=100)
                    self._delete_keys_with_version(keys, old_version)

                    if cursor == 0:
                        break

        except Exception:
            # Redis error - silently fail
            pass

    def _invalidate_snapshot(self, fingerprint):
        # Initial hydration must preserve remote outage fallback. Only retire an
        # actual loaded snapshot, never unbound or legacy entries with no identity.
        if not fingerprint or fingerprint.startswith("remote-only:"):
            return
        try:
            for pattern in self._key_patterns():
                for key in self.redis.scan_iter(match=pattern, count=100):
                    self._delete_snapshot_entry(key, fingerprint)
        except Exception:
            # This cannot revoke later stale-worker writes or reach an offline
            # Redis. Snapshot-aware readers still enforce their local fences.
            pass

    def _delete_snapshot_entry(self, key, fingerprint):
        if self._is_version_key(key):
            return
        data = self.redis.get(key)
        entry = self._deserialize_entry(data)
        if entry and entry._snapshot_fingerprint == fingerprint:
            # EVAL is supported by redis-py and executes atomically on one key
            # (also safe for Redis Cluster). Script errors propagate to the
            # best-effort scan; never fall back to an unsafe GET/DELETE.
            self.redis.eval(
                "if redis.call('get', KEYS[1]) == ARGV[1] then "
                "return redis.call('del', KEYS[1]) end return 0",
                1,
                key,
                data,
            )

    def _delete_keys_with_version(self, keys, old_version):
        for key in keys:
            if self._is_version_key(key):
                continue
            try:
                if self._key_has_version(key, old_version):
                    self.redis.delete(key)
            except (json.JSONDecodeError, KeyError):
                # If we can't parse the entry, delete it to be safe
                self.redis.delete(key)

    def _is_version_key(self, key):
        return self._redis_key_to_string(key) == self.version_key

    def _redis_key_to_string(self, key):
        if isinstance(key, bytes):
            return key.decode()
        return key

    def _key_has_version(self, key, old_version):
        data = self.redis.get(key)
        if not data:
            return False
        return json.loads(data).get("flag_version") == old_version

    def clear(self):
        try:
            # Delete all keys matching our patterns
            for pattern in self._key_patterns():
                cursor = 0
                while True:
                    cursor, keys = self.redis.scan(cursor, match=pattern, count=100)
                    if keys:
                        self.redis.delete(*keys)
                    if cursor == 0:
                        break
        except Exception:
            # Redis error - silently fail
            pass


def convert_to_datetime_aware(date_obj):
    if date_obj.tzinfo is None:
        date_obj = date_obj.replace(tzinfo=timezone.utc)
    return date_obj


def str_icontains(source, search):
    """
    Check if a string contains another string, ignoring case.

    Args:
        source: The string to search within
        search: The substring to search for

    Returns:
        bool: True if search is a substring of source (case-insensitive), False otherwise

    Examples:
        >>> str_icontains("Hello World", "WORLD")
        True
        >>> str_icontains("Hello World", "python")
        False
    """
    return str(search).casefold() in str(source).casefold()


def str_iequals(value, comparand):
    """
    Check if a string equals another string, ignoring case.

    Args:
        value: The string to compare
        comparand: The string to compare with

    Returns:
        bool: True if value and comparand are equal (case-insensitive), False otherwise

    Examples:
        >>> str_iequals("Hello World", "hello world")
        True
        >>> str_iequals("Hello World", "hello")
        False
    """
    return str(value).casefold() == str(comparand).casefold()


def str_istartswith(source, search):
    """
    Check if a string starts with another string, ignoring case.

    Args:
        source: The string to check
        search: The prefix to look for

    Returns:
        bool: True if source starts with search (case-insensitive), False otherwise

    Examples:
        >>> str_istartswith("Hello World", "HELLO")
        True
        >>> str_istartswith("Hello World", "World")
        False
    """
    return str(source).casefold().startswith(str(search).casefold())


def str_iendswith(source, search):
    """
    Check if a string ends with another string, ignoring case.

    Args:
        source: The string to check
        search: The suffix to look for

    Returns:
        bool: True if source ends with search (case-insensitive), False otherwise

    Examples:
        >>> str_iendswith("Hello World", "WORLD")
        True
        >>> str_iendswith("Hello World", "Hello")
        False
    """
    return str(source).casefold().endswith(str(search).casefold())


def _platform_release():
    release = getattr(platform, "release", None)
    if callable(release):
        return release()
    return ""


def _get_windows_os_info():
    win32_ver = getattr(platform, "win32_ver", None)
    if callable(win32_ver):
        return "Windows", win32_ver()[0] or "", ""
    return "Windows", "", ""


def _get_macos_info():
    mac_ver = getattr(platform, "mac_ver", None)
    if callable(mac_ver):
        return "Mac OS X", mac_ver()[0] or "", ""
    return "Mac OS X", "", ""


def _get_linux_os_info():
    linux_info = distro.info()
    return "Linux", linux_info["version"] or "", distro.name() or ""


def _get_platform_os_info(platform_name):
    if platform_name.startswith("win"):
        return _get_windows_os_info()
    if platform_name == "darwin":
        return _get_macos_info()
    if platform_name.startswith("linux"):
        return _get_linux_os_info()
    if platform_name.startswith("freebsd"):
        return "FreeBSD", _platform_release(), ""
    return platform_name, _platform_release(), ""


def get_os_info():
    """
    Returns standardized OS name, version and distro (in case of Linux) information.
    Similar to how user agent parsing works in JS.
    """
    os_name, os_version, os_distro = _get_platform_os_info(sys.platform)

    info = {
        "$os": os_name,
        "$os_version": os_version,
    }
    if os_distro:
        info["$os_distro"] = os_distro

    return info


# The OS lookups cost tens of microseconds per call (a plist read on macOS) and
# their results cannot change while the process runs, so compute them once.
@lru_cache(maxsize=1)
def _system_context() -> dict[str, Any]:
    return {
        "$python_runtime": platform.python_implementation(),
        "$python_version": "%s.%s.%s" % (sys.version_info[:3]),
        **get_os_info(),
    }


def system_context() -> dict[str, Any]:
    return dict(_system_context())
