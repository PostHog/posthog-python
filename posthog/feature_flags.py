import calendar
import datetime
import hashlib
import itertools
import json
import logging
import math
import numbers
import re
import warnings
from collections.abc import Iterable, Mapping
from decimal import Decimal
from enum import Enum
from functools import lru_cache as _lru_cache
from typing import Any, NamedTuple, NoReturn, Optional

from posthog import utils as utils
from posthog.types import FlagValue, UnresolvedFlagReason
from posthog.utils import convert_to_datetime_aware
from posthog.utils import is_valid_regex as is_valid_regex

__LONG_SCALE__ = float(0xFFFFFFFFFFFFFFF)

log = logging.getLogger("posthog")

# Tracks (flag_key, reason) pairs already warned about for malformed flag
# dependency conditions, so the warning fires at most once per process instead
# of on every get_feature_flag call. A plain set is safe under the GIL; a rare
# duplicate warning from a race is acceptable.
_warned_malformed_flag_dependencies: set = set()

NONE_VALUES_ALLOWED_OPERATORS = ["is_not"]

# The flags service rejects longer known-absent key lists with HTTP 400.
_MAX_KNOWN_ABSENT_KEYS = 1000
_PERSON_METADATA_KEY_PREFIX = "__posthog_person_metadata__"

# For a known-absent key these operators match, and every other operator does not.
_KNOWN_ABSENT_MATCHING_OPERATORS = frozenset(
    (
        "is_not_set",
        "is_not",
        "not_icontains",
        "not_icontains_multi",
        "not_starts_with",
        "not_ends_with",
        "not_regex",
    )
)


_NOT_SUPPLIED = object()


class _KnownAbsent:
    """Value of a property the caller listed as known absent, in the property maps
    used for local evaluation.

    Only a filter on the listing's own properties reads the key as absent: a
    ``person`` filter (or one without a type) for a person listing, and a
    ``group`` filter of the same group type for a group listing. A ``group``
    filter without a group type reads
    the condition's group type, whose properties are the map it is evaluated
    against, at the top level of a condition and in its cohorts alike. Any other
    filter reads the value the listing replaced, as if the key were not listed.
    """

    __slots__ = ("filter_type", "group_type_index", "replaced_value")

    def __init__(
        self,
        filter_type: str,
        group_type_index: Optional[str],
        replaced_value: Any,
    ):
        self.filter_type = filter_type
        self.group_type_index = group_type_index
        self.replaced_value = replaced_value

    def applies_to(self, prop) -> bool:
        filter_type = prop.get("type")
        if filter_type in (None, ""):
            # Older definitions omit the type of a person property filter.
            filter_type = "person"
        if filter_type != self.filter_type:
            return False
        if self.filter_type == "person":
            return True
        filter_group_type_index = prop.get("group_type_index")
        if filter_group_type_index is None:
            return True
        return self.group_type_index is not None and self.group_type_index == str(
            filter_group_type_index
        )

    def __repr__(self) -> str:
        return "<known absent>"


def _supplied_value(property_values, key, prop) -> Any:
    """Return the value local evaluation reads for ``prop``: a ``_KnownAbsent``
    when the listing applies to it, else the supplied value or ``_NOT_SUPPLIED``."""
    value = property_values.get(key, _NOT_SUPPLIED)
    if isinstance(value, _KnownAbsent) and not value.applies_to(prop):
        return value.replaced_value
    return value


def _known_absent_key_list(keys, field: str) -> Optional[list[str]]:
    if keys is None:
        return None
    # A mapping is iterable, so check for it to catch a property map passed by
    # mistake. A dict's .keys() view is not a mapping and is accepted.
    if isinstance(keys, (str, bytes, bytearray, Mapping)) or not isinstance(
        keys, Iterable
    ):
        raise TypeError(f"{field} must be a collection of strings")
    # Read one key past the limit so an unbounded iterable can't exhaust memory.
    key_list = list(itertools.islice(keys, _MAX_KNOWN_ABSENT_KEYS + 1))
    if len(key_list) > _MAX_KNOWN_ABSENT_KEYS:
        raise ValueError(
            f"{field} allows at most {_MAX_KNOWN_ABSENT_KEYS} keys, got more"
        )
    if not all(isinstance(key, str) for key in key_list):
        raise TypeError(f"{field} must contain only strings")
    return key_list or None


def _validate_known_absent_keys(
    person_property_keys_known_absent: Optional[Iterable[str]],
    group_property_keys_known_absent: Optional[Mapping[str, Iterable[str]]],
) -> tuple[Optional[list[str]], Optional[dict[str, list[str]]]]:
    """Check the caller's known-absent keys against the flags service limits.

    Returns them as lists, with ``None`` for anything empty. Raises ``TypeError``
    for a wrong type and ``ValueError`` for a list over the limit, so nothing is
    evaluated or sent. Lists are never truncated.
    """
    if (
        person_property_keys_known_absent is None
        and group_property_keys_known_absent is None
    ):
        return None, None
    person_keys = _known_absent_key_list(
        person_property_keys_known_absent, "person_property_keys_known_absent"
    )
    if group_property_keys_known_absent is None:
        return person_keys, None
    if not isinstance(group_property_keys_known_absent, Mapping):
        raise TypeError(
            "group_property_keys_known_absent must map group types to collections of strings"
        )
    group_keys: dict[str, list[str]] = {}
    for group_type, keys in group_property_keys_known_absent.items():
        if not isinstance(group_type, str) or keys is None:
            raise TypeError(
                "group_property_keys_known_absent must map group types to collections of strings"
            )
        key_list = _known_absent_key_list(
            keys, f"group_property_keys_known_absent[{group_type!r}]"
        )
        if key_list:
            group_keys[group_type] = key_list
    return person_keys, group_keys or None


def _mark_known_absent_properties(
    person_properties: dict[str, Any],
    group_properties: dict[str, dict[str, Any]],
    person_property_keys_known_absent: Optional[list[str]],
    group_property_keys_known_absent: Optional[dict[str, list[str]]],
    group_type_mapping: Optional[Mapping[str, str]],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Return copies of the local evaluation property maps with each listed key
    set to a ``_KnownAbsent`` that keeps the supplied or SDK-added value.

    Each key is marked once, so a repeated key can't wrap its own marker."""
    if person_property_keys_known_absent:
        person_properties = dict(person_properties)
        for key in dict.fromkeys(person_property_keys_known_absent):
            # Known absence never hides a persons-table field.
            if not key.startswith(_PERSON_METADATA_KEY_PREFIX):
                person_properties[key] = _KnownAbsent(
                    "person", None, person_properties.get(key, _NOT_SUPPLIED)
                )
    if group_property_keys_known_absent:
        group_type_indexes = {
            group_type: index
            for index, group_type in (group_type_mapping or {}).items()
        }
        group_properties = dict(group_properties)
        for group_type, keys in group_property_keys_known_absent.items():
            properties = dict(group_properties.get(group_type) or {})
            for key in dict.fromkeys(keys):
                properties[key] = _KnownAbsent(
                    "group",
                    group_type_indexes.get(group_type),
                    properties.get(key, _NOT_SUPPLIED),
                )
            group_properties[group_type] = properties
    return person_properties, group_properties


def _without_known_absent_markers(properties: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``properties`` without the listed keys, for the config version 2
    evaluator. It reads an omitted key as missing context, so a flag filtering on a
    listed key falls back to the flags service, which applies the listing."""
    return {
        key: value
        for key, value in properties.items()
        if not isinstance(value, _KnownAbsent)
    }


def _warn_malformed_flag_dependency_once(flag_key, reason):
    """Emit a throttled warning for a malformed flag dependency condition.

    Mirrors the server-side Rust evaluator, which logs before treating the
    condition as not matching, so customers can discover broken flag
    definitions locally. Deduplicated on (flag_key, reason) to avoid spamming
    hot evaluation paths.
    """
    key = (flag_key, reason)
    if key in _warned_malformed_flag_dependencies:
        return
    _warned_malformed_flag_dependencies.add(key)
    log.warning(
        f"Flag dependency condition on '{flag_key or 'unknown'}' is malformed "
        f"({reason}); treating as not matching during local evaluation. "
        f"Fix this condition in the PostHog UI."
    )


class ConditionMatch(Enum):
    """Outcome of evaluating a single condition group.

    OUT_OF_ROLLOUT_BOUND means the group's property filters matched (or there were none)
    but the rollout percentage excluded the user — the only case that triggers a flag's
    ``early_exit`` short-circuit. Mirrors the server-side (Rust) engine's match cases.
    """

    MATCH = "match"
    NO_MATCH = "no_match"
    OUT_OF_ROLLOUT_BOUND = "out_of_rollout_bound"


# All operators supported by match_property, grouped by category.
EQUALITY_OPERATORS = ("exact", "is_not", "is_set", "is_not_set")
STRING_OPERATORS = (
    "icontains",
    "not_icontains",
    "icontains_multi",
    "not_icontains_multi",
    "regex",
    "not_regex",
    "starts_with",
    "not_starts_with",
    "ends_with",
    "not_ends_with",
)
NUMERIC_OPERATORS = ("gt", "gte", "lt", "lte")
DATE_OPERATORS = ("is_date_before", "is_date_after")
SEMVER_COMPARISON_OPERATORS = (
    "semver_eq",
    "semver_neq",
    "semver_gt",
    "semver_gte",
    "semver_lt",
    "semver_lte",
)
SEMVER_RANGE_OPERATORS = ("semver_tilde", "semver_caret", "semver_wildcard")
SEMVER_OPERATORS = SEMVER_COMPARISON_OPERATORS + SEMVER_RANGE_OPERATORS

PROPERTY_OPERATORS = (
    EQUALITY_OPERATORS
    + STRING_OPERATORS
    + NUMERIC_OPERATORS
    + DATE_OPERATORS
    + SEMVER_OPERATORS
)


class InconclusiveMatchError(Exception):
    """
    Raised when local evaluation can't determine a flag's value. ``reason`` says
    why, as reported by ``FeatureFlagEvaluations.unresolved_flags``.

    Attributes:
        reason: Why local evaluation couldn't resolve the flag.
    """

    reason: UnresolvedFlagReason = UnresolvedFlagReason.UNSUPPORTED_DEFINITION

    def __init__(self, *args, reason: Optional[UnresolvedFlagReason] = None):
        super().__init__(*args)
        if reason is not None:
            self.reason = reason


class RequiresServerEvaluation(Exception):
    """
    Raised when feature flag evaluation requires server-side data that is not
    available locally (e.g., static cohorts).

    This error should propagate immediately to trigger API fallback, unlike
    InconclusiveMatchError which allows trying other conditions.

    Attributes:
        reason: Why the flag needs server-side evaluation.
    """

    reason: UnresolvedFlagReason = UnresolvedFlagReason.UNSUPPORTED_DEFINITION

    def __init__(self, *args, reason: Optional[UnresolvedFlagReason] = None):
        super().__init__(*args)
        if reason is not None:
            self.reason = reason


class _DeferredRegex(InconclusiveMatchError):
    """An unchecked regex may select a different value in an ordered condition."""


class _DeferredDependency(NamedTuple):
    """The evaluation cache entry of a dependency that deferred to the server, so a
    later reference raises the same error type without evaluating it again."""

    error_type: type[RequiresServerEvaluation | _DeferredRegex]
    message: str

    def error(self) -> RequiresServerEvaluation | _DeferredRegex:
        return self.error_type(
            self.message, reason=UnresolvedFlagReason.UNRESOLVED_DEPENDENCY
        )


# When several causes apply to one flag, the spec reports the first reason in this
# order, so every SDK picks the same reason whatever order it inspects filters in.
_UNRESOLVED_REASON_PRECEDENCE = (
    UnresolvedFlagReason.EXPERIENCE_CONTINUITY,
    UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
    UnresolvedFlagReason.UNRESOLVED_DEPENDENCY,
    UnresolvedFlagReason.MISSING_CONTEXT,
)


def _pick_unresolved_reason(
    current: Optional[UnresolvedFlagReason], new: UnresolvedFlagReason
) -> UnresolvedFlagReason:
    if current is None:
        return new
    return min(current, new, key=_UNRESOLVED_REASON_PRECEDENCE.index)


# This function takes a bucketing value and a feature flag key and returns a float between 0 and 1.
# Given the same bucketing value and key, it'll always return the same float. These floats are
# uniformly distributed between 0 and 1, so if we want to show this feature to 20% of traffic
# we can do _hash(key, bucketing_value) < 0.2
def _hash(
    key: str, bucketing_value: str, salt: str = "", separator: str = "."
) -> float:
    hash_key = f"{key}{separator}{bucketing_value}{salt}"
    hash_val = int(hashlib.sha1(hash_key.encode("utf-8")).hexdigest()[:15], 16)
    return hash_val / __LONG_SCALE__


def _holdout_hash(bucketing_value: str) -> float:
    """Hash a bucketing value for holdout membership, matching the server.

    The separator is the whole point: the server hashes `holdout-<value>`, while flag
    rollout hashing joins with a dot. Taking the default separator here would still look
    uniform and deterministic while holding out a different set of people than the server.
    """
    return _hash("holdout", bucketing_value, separator="-")


def _get_holdout_variant(flag, bucketing_value) -> Optional[str]:
    """The `holdout-<id>` variant this value is held out into, or None.

    Mirrors the server's evaluation order: a held-out value never reaches the flag's
    release conditions, so callers check this before matching any condition.
    """
    filters = flag.get("filters")
    if not filters or not filters.get("holdout"):
        return None
    percentage = _holdout_exclusion_percentage(flag)
    if percentage is None:
        return None

    # The server treats 100 as "everyone" without hashing, so a 100% holdout can't
    # miss on a hash boundary.
    if percentage != 100.0 and _holdout_hash(bucketing_value) > percentage / 100:
        return None

    return f"holdout-{flag['filters']['holdout']['id']}"


def _holdout_exclusion_percentage(flag) -> Optional[float]:
    """The flag's holdout exclusion percentage, or None without a holdout.

    The server clamps out-of-range percentages rather than rejecting them.
    """
    holdout = (flag.get("filters") or {}).get("holdout")
    if not holdout:
        return None

    exclusion_percentage = holdout.get("exclusion_percentage")
    if exclusion_percentage is None or holdout.get("id") is None:
        return None

    return min(max(float(exclusion_percentage), 0.0), 100.0)


def get_matching_variant(flag, bucketing_value):
    hash_value = _hash(flag["key"], bucketing_value, salt="variant")
    for variant in variant_lookup_table(flag):
        if hash_value >= variant["value_min"] and hash_value < variant["value_max"]:
            return variant["key"]
    return None


def variant_lookup_table(feature_flag):
    lookup_table = []
    value_min = 0
    multivariates = ((feature_flag.get("filters") or {}).get("multivariate") or {}).get(
        "variants"
    ) or []
    for variant in multivariates:
        value_max = value_min + variant["rollout_percentage"] / 100
        lookup_table.append(
            {"value_min": value_min, "value_max": value_max, "key": variant["key"]}
        )
        value_min = value_max
    return lookup_table


# Built once: a tuple written in the check would be built on every evaluation.
_NUMBER_TYPES = (int, float)


def _is_config_version_1(flag) -> bool:
    """Whether a flag definition is config version 1, the format this module reads.

    It is when ``filters.version`` is absent or the number 1. Any other value, also
    one that is not a number, belongs to the config version 2 evaluator, which
    accepts only version 2.
    """
    filters = flag.get("filters") if isinstance(flag, dict) else None
    if not isinstance(filters, dict) or "version" not in filters:
        return True
    version = filters["version"]
    # bool is an int subclass, so True == 1 would read as version 1 without this.
    return (
        isinstance(version, _NUMBER_TYPES)
        and not isinstance(version, bool)
        and version == 1
    )


def _flag_dependency_shape_problem(prop) -> Optional[str]:
    """Describe why a flag dependency condition is malformed, or return None.

    Shared by local evaluation and the load-time classifier, so the two agree."""
    operator = prop.get("operator", "exact")
    if operator != "flag_evaluates_to":
        return f"invalid operator '{operator}'"
    # Test `is None`, not truthiness: `False` is a valid expected value (the case
    # flag dependencies exist for).
    if not prop.get("key") or prop.get("value") is None:
        return "missing key or value"
    return None


def evaluate_flag_dependency(
    property,
    flags_by_key,
    evaluation_cache,
    distinct_id,
    properties,
    cohort_properties,
    device_id=None,
    property_matching_version: int = 1,
    timezone: Optional[datetime.tzinfo] = None,
    *,
    _evaluation_context=None,
):
    """
    Evaluate a flag dependency condition under local evaluation.

    The dependency_chain only establishes the order in which flags are evaluated
    and cached (the referenced flag itself is always the last member). The
    outcome is decided solely by comparing the referenced flag's evaluated value
    against the condition's expected value; ancestors influence it only through
    the referenced flag's own recursive evaluation.

    The referenced flag is evaluated as if it were evaluated directly with the
    top-level inputs in ``_evaluation_context``, using its own aggregation, property
    context and bucketing identifier, as the flags service does.

    Args:
        property: Flag property with type="flag" and dependency_chain
        flags_by_key: Dictionary of all flags by their key
        evaluation_cache: Cache for storing evaluation results
        distinct_id: The distinct ID being evaluated
        properties: Person properties for evaluation
        cohort_properties: Cohort properties for evaluation
        device_id: The device ID for bucketing (optional)
        _evaluation_context: The top-level inputs of the evaluation. Without it,
            the referenced flag reads ``properties`` as person properties and no
            groups.

    Returns:
        bool: Whether the referenced flag's evaluated value matches the
            condition's expected value. A malformed condition shape (wrong
            operator, missing key, or missing value) is a definitive local
            no-match and returns False, mirroring the server-side evaluator.

    Raises:
        InconclusiveMatchError: If the chain cannot be conclusively evaluated
            locally (referenced flag missing, an inconclusive dependency,
            circular dependency, or missing evaluation context).
    """
    if flags_by_key is None or evaluation_cache is None:
        # Cannot evaluate flag dependencies without required context
        raise InconclusiveMatchError(
            f"Cannot evaluate flag dependency on '{property.get('key', 'unknown')}' without flags_by_key and evaluation_cache",
            reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        )

    # Validate the condition shape before walking the chain. A malformed shape
    # is a definitive no-match (return False), mirroring the server-side Rust
    # evaluator (match_flag_value_to_flag_filter). Raising InconclusiveMatchError
    # here would force a billable /flags network fallback on every evaluation of
    # the affected flag.
    flag_key = property.get("key")
    expected_value = property.get("value")

    shape_problem = _flag_dependency_shape_problem(property)
    if shape_problem is not None:
        _warn_malformed_flag_dependency_once(flag_key, shape_problem)
        return False

    dependency_chain = _get_dependency_chain(property)
    _assert_dependency_definitions_loaded(
        dependency_chain, flags_by_key, evaluation_cache
    )
    _assert_dependency_formats_supported(dependency_chain, flags_by_key)
    if _evaluation_context is None:
        _evaluation_context = _FlagEvaluationContext(
            distinct_id=distinct_id,
            groups={},
            person_properties=properties,
            group_properties={},
            group_type_mapping={},
            device_id=device_id,
        )
    _evaluate_dependency_chain(
        dependency_chain,
        flags_by_key,
        evaluation_cache,
        _evaluation_context,
        cohort_properties,
        property_matching_version,
        timezone,
    )

    # The condition matches iff the referenced flag's value matches the expected
    # value. None means inconclusive or not evaluated — distinct from a
    # definitive False, which must be allowed to match `expected_value=False`.
    actual_value = evaluation_cache.get(flag_key)
    if isinstance(actual_value, _DeferredDependency):
        raise actual_value.error()
    if actual_value is None:
        # A referenced flag that has no loaded definition or is missing from the
        # chain is a definition problem, not an unresolved dependency.
        reason = (
            UnresolvedFlagReason.UNRESOLVED_DEPENDENCY
            if flag_key in flags_by_key and flag_key in evaluation_cache
            else UnresolvedFlagReason.UNSUPPORTED_DEFINITION
        )
        raise InconclusiveMatchError(
            f"Flag dependency '{flag_key}' was inconclusive or not evaluated",
            reason=reason,
        )
    return matches_dependency_value(expected_value, actual_value)


def _get_dependency_chain(property):
    # Check if dependency_chain is present - it should always be provided for flag dependencies
    if "dependency_chain" not in property:
        # Missing dependency_chain indicates malformed server data
        raise InconclusiveMatchError(
            f"Flag dependency property for '{property.get('key', 'unknown')}' is missing required 'dependency_chain' field",
            reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        )

    flag_key = property.get("key")
    dependency_chain = property["dependency_chain"]

    if not isinstance(dependency_chain, list):
        raise InconclusiveMatchError(
            f"Flag dependency property for '{flag_key}' has an invalid 'dependency_chain' field",
            reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        )

    # Handle circular dependency (empty chain means circular)
    if len(dependency_chain) == 0:
        log.debug(f"Circular dependency detected for flag: {property.get('key')}")
        raise InconclusiveMatchError(
            f"Circular dependency detected for flag '{property.get('key', 'unknown')}'",
            reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        )

    return dependency_chain


def _assert_dependency_definitions_loaded(
    dependency_chain, flags_by_key, evaluation_cache
):
    # A dependency with no definition outranks one that is only inconclusive, so
    # check the whole chain before evaluating any of it.
    missing_dependency = next(
        (
            key
            for key in dependency_chain
            if key not in evaluation_cache and not flags_by_key.get(key)
        ),
        None,
    )
    if missing_dependency is not None:
        evaluation_cache[missing_dependency] = None
        raise InconclusiveMatchError(
            f"Cannot evaluate flag dependency '{missing_dependency}' - flag not found in local flags",
            reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        )


def _assert_dependency_formats_supported(dependency_chain, flags_by_key):
    # A config version 1 flag cannot depend on a config version 2 flag: reading one
    # here as version 1 would give it a value. Like a cohort missing from the local
    # cohorts, the filter sends the whole flag to the server, unless an earlier filter
    # of the same condition was inconclusive. That filter then takes precedence, as for
    # any inconclusive filter, and a later condition can still answer for the flag.
    # The flags service leaves a version 1 flag that depends on a version 2 flag out
    # of the definitions feed, so this is a guard.
    for key in dependency_chain:
        if not _is_config_version_1(flags_by_key.get(key)):
            raise RequiresServerEvaluation(
                f"Flag dependency '{key}' is not a config version 1 flag",
                reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
            )


def _evaluate_dependency_chain(
    dependency_chain,
    flags_by_key,
    evaluation_cache,
    _evaluation_context: "_FlagEvaluationContext",
    cohort_properties,
    property_matching_version,
    timezone,
):
    # Evaluate and cache each flag in the chain; members already cached are
    # skipped. This does not decide the outcome — it only populates the cache.
    for dep_flag_key in dependency_chain:
        if dep_flag_key in evaluation_cache:
            cached = evaluation_cache[dep_flag_key]
            if isinstance(cached, _DeferredDependency):
                raise cached.error()
            continue
        _evaluate_dependency(
            dep_flag_key,
            flags_by_key,
            evaluation_cache,
            _evaluation_context,
            cohort_properties,
            property_matching_version,
            timezone,
        )


def _evaluate_dependency(
    dep_flag_key,
    flags_by_key,
    evaluation_cache,
    _evaluation_context: "_FlagEvaluationContext",
    cohort_properties,
    property_matching_version,
    timezone,
):
    dep_flag = flags_by_key[dep_flag_key]

    # Same order as _compute_flag_locally: an inactive flag is false whatever its
    # experience continuity setting.
    if not dep_flag.get("active"):
        evaluation_cache[dep_flag_key] = False
        return

    if dep_flag.get("ensure_experience_continuity"):
        evaluation_cache[dep_flag_key] = None
        raise InconclusiveMatchError(
            f"Cannot evaluate flag dependency '{dep_flag_key}' - flag has experience continuity enabled",
            reason=UnresolvedFlagReason.UNRESOLVED_DEPENDENCY,
        )

    # Evaluate the dependency as if it were evaluated directly with the same
    # inputs, so it reads its own aggregation's properties and bucketing value.
    try:
        dep_result = _compute_flag_locally(
            dep_flag,
            _evaluation_context,
            cohort_properties=cohort_properties,
            flags_by_key=flags_by_key,
            property_matching_version=property_matching_version,
            timezone=timezone,
            evaluation_cache=evaluation_cache,
            warn_on_unknown_groups=False,
        )
        evaluation_cache[dep_flag_key] = dep_result
    except (RequiresServerEvaluation, _DeferredRegex) as e:
        # Cache how the dependency deferred. None would turn the next lookup into
        # an ordinary inconclusive match and lose that information.
        deferred = _DeferredDependency(
            type(e), f"Cannot evaluate flag dependency '{dep_flag_key}': {e}"
        )
        evaluation_cache[dep_flag_key] = deferred
        raise deferred.error() from e
    except InconclusiveMatchError as e:
        # If we can't evaluate a dependency, store None and propagate the error
        evaluation_cache[dep_flag_key] = None
        raise InconclusiveMatchError(
            f"Cannot evaluate flag dependency '{dep_flag_key}': {e}",
            reason=UnresolvedFlagReason.UNRESOLVED_DEPENDENCY,
        ) from e


def matches_dependency_value(expected_value, actual_value):
    """
    Check if the actual flag value matches the expected dependency value.

    This follows the same logic as the C# MatchesDependencyValue function:
    - String variant case: check for exact match or boolean true
    - Boolean case: must match expected boolean value

    Args:
        expected_value: The expected value from the property
        actual_value: The actual value returned by the flag evaluation

    Returns:
        bool: True if the values match according to flag dependency rules
    """
    # String variant case - check for exact match or boolean true
    if isinstance(actual_value, str) and len(actual_value) > 0:
        if isinstance(expected_value, bool):
            # Any variant matches boolean true
            return expected_value
        elif isinstance(expected_value, str):
            # variants are case-sensitive, hence our comparison is too
            return actual_value == expected_value
        else:
            return False

    # Boolean case - must match expected boolean value
    elif isinstance(actual_value, bool) and isinstance(expected_value, bool):
        return actual_value == expected_value

    # Default case
    return False


def resolve_bucketing_value(flag, distinct_id, device_id=None):
    """Resolve the bucketing value for a flag based on its bucketing_identifier setting.

    Returns:
        The appropriate identifier string to use for hashing/bucketing.

    Raises:
        InconclusiveMatchError: If the flag requires device_id but none was provided.
    """
    flag_filters = flag.get("filters") or {}
    bucketing_identifier = flag.get("bucketing_identifier") or flag_filters.get(
        "bucketing_identifier"
    )
    if bucketing_identifier == "device_id":
        if not device_id:
            raise InconclusiveMatchError(
                "Flag requires device_id for bucketing but none was provided",
                reason=UnresolvedFlagReason.MISSING_CONTEXT,
            )
        return device_id
    return distinct_id


class _FlagEvaluationContext(NamedTuple):
    """The top-level inputs of a local flag evaluation. A flag dependency is
    evaluated from them as if it were evaluated directly."""

    distinct_id: Any
    groups: Mapping[str, Any]
    person_properties: dict[str, Any]
    group_properties: dict[str, dict[str, Any]]
    group_type_mapping: Mapping[str, str]
    device_id: Optional[str]


def _compute_flag_locally(
    flag,
    _evaluation_context: _FlagEvaluationContext,
    *,
    cohort_properties,
    flags_by_key,
    property_matching_version: int,
    timezone: Optional[datetime.tzinfo] = None,
    evaluation_cache: dict[str, FlagValue | _DeferredDependency | None],
    warn_on_unknown_groups: bool,
) -> FlagValue:
    """Evaluate ``flag`` locally with its own aggregation, property context and
    bucketing value."""
    if not flag.get("active"):
        return False

    if flag.get("ensure_experience_continuity", False):
        raise InconclusiveMatchError(
            "Flag has experience continuity enabled",
            reason=UnresolvedFlagReason.EXPERIENCE_CONTINUITY,
        )

    distinct_id = _evaluation_context.distinct_id
    groups = _evaluation_context.groups
    group_properties = _evaluation_context.group_properties
    group_type_mapping = _evaluation_context.group_type_mapping
    device_id = _evaluation_context.device_id
    flag_filters = flag.get("filters") or {}
    aggregation_group_type_index = flag_filters.get("aggregation_group_type_index")

    if aggregation_group_type_index is not None:
        group_name = group_type_mapping.get(str(aggregation_group_type_index))

        if not group_name:
            log.warning(
                f"[FEATURE FLAGS] Unknown group type index {aggregation_group_type_index} for feature flag {flag['key']}"
            )
            # failover to `/flags`
            raise InconclusiveMatchError(
                "Flag has unknown group type index",
                reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
            )

        if not _is_usable_group_key(groups.get(group_name)):
            # The server would hash an empty group key for the holdout, so a
            # holdout that can exclude anyone needs the group key.
            if (_holdout_exclusion_percentage(flag) or 0.0) > 0.0:
                raise InconclusiveMatchError(
                    f"Group flag {flag['key']} has a holdout and no group key was passed",
                    reason=_get_definition_unresolved_reason(
                        flag, flags_by_key, cohort_properties, group_type_mapping
                    )
                    or UnresolvedFlagReason.MISSING_CONTEXT,
                )
            # Conditions aggregated by this group are skipped; the flag's person
            # conditions still run.
            message = f"[FEATURE FLAGS] Skipping group conditions of feature flag {flag['key']} without a group key"
            if warn_on_unknown_groups:
                log.warning(message)
            else:
                log.debug(message)
            # Like the server, the flag-level identifier is then an empty string.
            return match_feature_flag_properties(
                flag,
                distinct_id,
                {},
                cohort_properties=cohort_properties,
                flags_by_key=flags_by_key,
                property_matching_version=property_matching_version,
                timezone=timezone,
                evaluation_cache=evaluation_cache,
                device_id=device_id,
                bucketing_value="",
                group_type_mapping=group_type_mapping,
                groups=groups,
                group_properties=group_properties,
                _evaluation_context=_evaluation_context,
            )

        if group_name not in group_properties:
            raise InconclusiveMatchError(
                f"Flag has no group properties for group '{group_name}'",
                reason=UnresolvedFlagReason.MISSING_CONTEXT,
            )
        group_key = _group_key_to_string(groups[group_name])
        return match_feature_flag_properties(
            flag,
            group_key,
            group_properties[group_name],
            cohort_properties=cohort_properties,
            flags_by_key=flags_by_key,
            property_matching_version=property_matching_version,
            timezone=timezone,
            evaluation_cache=evaluation_cache,
            device_id=device_id,
            bucketing_value=group_key,
            group_type_mapping=group_type_mapping,
            groups=groups,
            group_properties=group_properties,
            _evaluation_context=_evaluation_context,
        )

    try:
        bucketing_value = resolve_bucketing_value(flag, distinct_id, device_id)
    except InconclusiveMatchError as e:
        # No condition is checked without a bucketing value, so a cause in
        # the definition also applies and outranks missing_context.
        e.reason = (
            _get_definition_unresolved_reason(
                flag, flags_by_key, cohort_properties, group_type_mapping
            )
            or e.reason
        )
        raise
    return match_feature_flag_properties(
        flag,
        distinct_id,
        _evaluation_context.person_properties,
        cohort_properties=cohort_properties,
        flags_by_key=flags_by_key,
        property_matching_version=property_matching_version,
        timezone=timezone,
        evaluation_cache=evaluation_cache,
        device_id=device_id,
        bucketing_value=bucketing_value,
        group_type_mapping=group_type_mapping,
        groups=groups,
        group_properties=group_properties,
        _evaluation_context=_evaluation_context,
    )


def match_feature_flag_properties(
    flag,
    distinct_id,
    properties,
    *,
    cohort_properties=None,
    flags_by_key=None,
    evaluation_cache=None,
    device_id=None,
    bucketing_value=None,
    group_type_mapping=None,
    groups=None,
    group_properties=None,
    property_matching_version: int = 1,
    timezone: Optional[datetime.tzinfo] = None,
    _evaluation_context=None,
) -> FlagValue:
    if bucketing_value is None:
        warnings.warn(
            "Calling match_feature_flag_properties() without bucketing_value is deprecated. "
            "Pass bucketing_value explicitly. This fallback will be removed in a future major release.",
            DeprecationWarning,
            stacklevel=2,
        )
        bucketing_value = resolve_bucketing_value(flag, distinct_id, device_id)

    flag_filters = flag.get("filters") or {}

    if flag_filters.get("feature_enrollment") is True:
        enrolled = _match_feature_enrollment(flag, flag_filters, properties)
        if enrolled is not None:
            return enrolled

    # Holdouts are evaluated before release conditions, so a held-out value is excluded
    # from the flag's targeting entirely rather than being bucketed into a variant.
    holdout_variant = _get_holdout_variant(flag, bucketing_value)
    if holdout_variant is not None:
        return holdout_variant

    if _evaluation_context is None:
        _evaluation_context = _FlagEvaluationContext(
            distinct_id=distinct_id,
            groups=groups or {},
            person_properties=properties,
            group_properties=group_properties or {},
            group_type_mapping=group_type_mapping or {},
            device_id=device_id,
        )

    return _match_flag_conditions(
        flag,
        flag_filters,
        distinct_id,
        properties,
        cohort_properties or {},
        flags_by_key,
        evaluation_cache,
        device_id,
        bucketing_value,
        group_type_mapping or {},
        groups,
        group_properties or {},
        property_matching_version,
        timezone,
        _evaluation_context,
    )


def _match_flag_conditions(
    flag,
    flag_filters,
    distinct_id,
    properties,
    cohort_properties,
    flags_by_key,
    evaluation_cache,
    device_id,
    bucketing_value,
    group_type_mapping,
    groups,
    group_properties,
    property_matching_version,
    timezone,
    _evaluation_context,
) -> FlagValue:
    flag_conditions = flag_filters.get("groups") or []
    flag_aggregation = flag_filters.get("aggregation_group_type_index")
    early_exit_enabled = flag_filters.get("early_exit")
    inconclusive_reason: Optional[UnresolvedFlagReason] = None
    valid_variant_keys = _get_valid_variant_keys(flag_filters)
    deferred_values: set[FlagValue] = set()

    for condition in flag_conditions:
        try:
            match_result, value, deferred_reason = _match_flag_condition(
                flag,
                distinct_id,
                condition,
                properties,
                cohort_properties,
                flags_by_key,
                evaluation_cache,
                device_id,
                bucketing_value,
                group_type_mapping,
                groups,
                group_properties,
                property_matching_version,
                timezone,
                flag_aggregation,
                valid_variant_keys,
                _evaluation_context,
            )
        except RequiresServerEvaluation as e:
            _enrich_server_evaluation_reason(
                e,
                flag,
                flags_by_key,
                cohort_properties,
                group_type_mapping,
            )
            e.reason = _pick_unresolved_reason(inconclusive_reason, e.reason)
            raise
        except InconclusiveMatchError as e:
            # Evaluation error (bad regex, invalid date, missing property, etc.)
            # Track that we had an inconclusive match, but try other conditions
            inconclusive_reason = _pick_unresolved_reason(inconclusive_reason, e.reason)
            continue
        if deferred_reason is not None:
            # If the server matches the regex, this condition can win before any
            # later match. A rollout miss can win only via early_exit.
            inconclusive_reason = _pick_unresolved_reason(
                inconclusive_reason, deferred_reason
            )
            if match_result == ConditionMatch.MATCH:
                deferred_values.add(value)
            elif early_exit_enabled:
                deferred_values.add(False)
            continue
        if match_result == ConditionMatch.MATCH:
            if deferred_values and deferred_values != {value}:
                break
            return value
        elif early_exit_enabled and match_result == ConditionMatch.OUT_OF_ROLLOUT_BOUND:
            # The condition's property filters (if any) matched and only the rollout check
            # failed, so re-evaluating later groups can't change the outcome. If an earlier
            # condition was inconclusive, stop here but preserve that result for fallback.
            break

    if inconclusive_reason is not None:
        error = _DeferredRegex if deferred_values else InconclusiveMatchError
        raise error(
            "Can't determine if feature flag is enabled or not with given properties",
            reason=inconclusive_reason,
        )

    # We can only return False when either all conditions are False, or
    # no condition was inconclusive.
    return False


def _get_condition_context(
    flag,
    condition,
    flag_aggregation,
    properties,
    bucketing_value,
    group_type_mapping,
    groups,
    group_properties,
    _evaluation_context,
):
    """The properties, bucketing value and aggregation a condition is matched
    with, or None when the condition is skipped. The aggregation is
    ``_NOT_SUPPLIED`` for a direct caller that passes no groups, whose filters read
    only the passed properties.

    A condition uses its own aggregation_group_type_index when it has the key, an
    explicit null meaning the person, and the flag-level aggregation otherwise.
    ``properties`` and ``bucketing_value`` are the flag-level aggregation's.
    """
    condition_aggregation = condition.get(
        "aggregation_group_type_index", flag_aggregation
    )

    routed_aggregation = _NOT_SUPPLIED if groups is None else condition_aggregation
    if condition_aggregation is None:
        if flag_aggregation is None:
            return properties, bucketing_value, routed_aggregation
        # A person condition of a group flag reads the person, not the group.
        return (
            _evaluation_context.person_properties,
            resolve_bucketing_value(
                flag, _evaluation_context.distinct_id, _evaluation_context.device_id
            ),
            routed_aggregation,
        )

    if condition_aggregation == flag_aggregation and (
        groups is None
        or (groups and str(condition_aggregation) not in group_type_mapping)
    ):
        # A direct caller that passes no groups, or groups without the group type
        # mapping, passes the flag-level group's properties and bucketing value.
        return properties, bucketing_value, routed_aggregation

    group_name = group_type_mapping.get(str(condition_aggregation))
    if not group_name or not _is_usable_group_key((groups or {}).get(group_name)):
        log.debug(
            "Skipping group condition for flag '%s': group type index %s not available",
            flag.get("key", ""),
            condition_aggregation,
        )
        return None
    if condition_aggregation == flag_aggregation:
        return properties, bucketing_value, condition_aggregation
    if group_name not in group_properties:
        raise InconclusiveMatchError(
            "Group properties were not passed",
            reason=UnresolvedFlagReason.MISSING_CONTEXT,
        )
    return (
        group_properties[group_name],
        _group_key_to_string(groups[group_name]),
        condition_aggregation,
    )


def _match_flag_condition(
    flag,
    distinct_id,
    condition,
    properties,
    cohort_properties,
    flags_by_key,
    evaluation_cache,
    device_id,
    bucketing_value,
    group_type_mapping,
    groups,
    group_properties,
    property_matching_version,
    timezone,
    flag_aggregation,
    valid_variant_keys,
    _evaluation_context,
):
    context = _get_condition_context(
        flag,
        condition,
        flag_aggregation,
        properties,
        bucketing_value,
        group_type_mapping,
        groups,
        group_properties,
        _evaluation_context,
    )
    if context is None:
        return ConditionMatch.NO_MATCH, None, None
    effective_properties, effective_bucketing, condition_aggregation = context
    deferred_reason = None
    try:
        match_result = is_condition_match(
            flag,
            distinct_id,
            condition,
            effective_properties,
            cohort_properties,
            flags_by_key,
            evaluation_cache,
            bucketing_value=effective_bucketing,
            device_id=device_id,
            property_matching_version=property_matching_version,
            timezone=timezone,
            _evaluation_context=_evaluation_context,
            _condition_aggregation=condition_aggregation,
        )
    except _DeferredRegex as e:
        deferred_reason = e.reason
        # Compute the outcome this group would have if its filters matched.
        match_result = _match_rollout(flag, condition, effective_bucketing)
    if match_result == ConditionMatch.MATCH:
        variant_override = condition.get("variant")
        if variant_override and variant_override in valid_variant_keys:
            variant = variant_override
        else:
            variant = get_matching_variant(flag, effective_bucketing)
        return match_result, variant or True, deferred_reason
    return match_result, None, deferred_reason


def _enrich_server_evaluation_reason(
    e, flag, flags_by_key, cohort_properties, group_type_mapping
):
    # Static cohort or other missing server-side data - must fallback to API.
    # The loop stops here, so a filter it did not reach can still carry a
    # higher-precedence reason in the flag's definition.
    try:
        definition_reason = _get_definition_unresolved_reason(
            flag, flags_by_key or {}, cohort_properties, group_type_mapping
        )
    except Exception:
        # A malformed definition must not stop the fallback to the server.
        definition_reason = None
    if definition_reason is not None:
        e.reason = _pick_unresolved_reason(e.reason, definition_reason)


def _get_valid_variant_keys(flag_filters):
    # Some filters can be explicitly set to null, which require accessing variants like so
    flag_variants = (flag_filters.get("multivariate") or {}).get("variants") or []
    return [variant["key"] for variant in flag_variants]


def _match_feature_enrollment(flag, flag_filters, properties) -> Optional[bool]:
    """Return the enrollment value, or None when the person is known not to be
    enrolled and evaluation continues to holdouts and release conditions."""
    enrollment_key = f"$feature_enrollment/{flag.get('key')}"
    if flag_filters.get("aggregation_group_type_index") is not None:
        raise InconclusiveMatchError(
            "Group flag has feature enrollment, which reads person properties",
            reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        )
    enrollment = _supplied_value(properties, enrollment_key, {"type": "person"})
    if isinstance(enrollment, _KnownAbsent):
        return None
    if enrollment is _NOT_SUPPLIED:
        raise InconclusiveMatchError(
            f"Flag has feature enrollment and '{enrollment_key}' was not passed",
            reason=UnresolvedFlagReason.MISSING_CONTEXT,
        )
    return enrollment is True or enrollment == "true"


# Filter types matched against the person or group properties the caller passes. Cohort
# and flag filters have their own matching. Any other type, such as "person_metadata"
# (a value /flags reads from the persons table, not from person properties), can't be
# evaluated locally: matching it against a caller property with the same key could
# disagree with /flags. A missing, null, or empty type is a person filter.
_PROPERTY_FILTER_TYPES = (None, "", "person", "group")


def _assert_property_filter_type_supported(prop) -> None:
    if prop.get("type") not in _PROPERTY_FILTER_TYPES:
        raise InconclusiveMatchError(
            f"Can't evaluate a '{prop['type']}' filter on '{prop.get('key')}' locally",
            reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        )


def _is_group_filter_without_group_type(prop, condition_aggregation) -> bool:
    """A group filter without ``group_type_index`` in a person condition has no
    group type to read."""
    return (
        prop.get("type") == "group"
        and prop.get("group_type_index") is None
        and condition_aggregation is None
    )


def _filter_properties(prop, properties, condition_aggregation, _evaluation_context):
    """The properties a condition filter reads, as the flags service routes it, or
    None when the filter can't match.

    In a group condition a person filter reads the person. A group filter whose
    ``group_type_index`` names another group type reads that group type. Other
    filters read the condition's ``properties``.
    """
    property_type = prop.get("type")
    if property_type == "person":
        if condition_aggregation is None:
            return properties
        return _evaluation_context.person_properties
    if property_type != "group":
        return properties
    if _is_group_filter_without_group_type(prop, condition_aggregation):
        raise InconclusiveMatchError(
            f"Can't evaluate group filter '{prop.get('key')}' without a group_type_index in a person condition locally",
            reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        )
    index = prop.get("group_type_index")
    if index is None or str(index) == str(condition_aggregation):
        return properties

    key = prop.get("key")
    absent = {key: _KnownAbsent("group", str(index), _NOT_SUPPLIED)}
    group_name = _evaluation_context.group_type_mapping.get(str(index))
    if not group_name:
        # The flags service can't tell which supplied group has this index, so with
        # any group context the filter doesn't match. Without it, the filter reads
        # no properties.
        return None if _has_group_context(_evaluation_context) else absent
    group_properties = _evaluation_context.group_properties.get(group_name) or {}
    if key not in group_properties and not _is_usable_group_key(
        _evaluation_context.groups.get(group_name)
    ):
        # Without a usable key there is no group to load properties for, so the
        # supplied properties are complete and a missing key is absent.
        return {**group_properties, **absent}
    return group_properties


def _has_group_context(_evaluation_context) -> bool:
    """A usable group key, or a supplied group property other than an unusable
    ``$group_key``, as the flags service decides."""
    if any(_is_usable_group_key(key) for key in _evaluation_context.groups.values()):
        return True
    for group_properties in _evaluation_context.group_properties.values():
        for key, value in (group_properties or {}).items():
            if isinstance(value, _KnownAbsent):
                # A listed key is not a supplied property.
                value = value.replaced_value
                if value is _NOT_SUPPLIED:
                    continue
            if key != "$group_key" or _is_usable_group_key(value):
                return True
    return False


def _match_condition_filter(
    prop,
    properties,
    cohort_properties,
    flags_by_key,
    evaluation_cache,
    distinct_id,
    *,
    device_id,
    property_matching_version: int,
    timezone: Optional[datetime.tzinfo],
    _evaluation_context,
    _condition_aggregation=_NOT_SUPPLIED,
    _routes_filter=False,
) -> bool:
    property_type = prop.get("type")
    if property_type == "cohort":
        return match_cohort(
            prop,
            properties,
            cohort_properties,
            flags_by_key,
            evaluation_cache,
            distinct_id,
            device_id=device_id,
            property_matching_version=property_matching_version,
            timezone=timezone,
            _evaluation_context=_evaluation_context,
            _condition_aggregation=_condition_aggregation,
        )
    if property_type == "flag":
        return evaluate_flag_dependency(
            prop,
            flags_by_key,
            evaluation_cache,
            distinct_id,
            properties,
            cohort_properties,
            device_id=device_id,
            property_matching_version=property_matching_version,
            timezone=timezone,
            _evaluation_context=_evaluation_context,
        )
    if (
        _routes_filter
        and _condition_aggregation is not _NOT_SUPPLIED
        and (
            property_type == "group"
            or (property_type == "person" and _condition_aggregation is not None)
        )
    ):
        properties = _filter_properties(
            prop, properties, _condition_aggregation, _evaluation_context
        )
        if properties is None:
            return False
    _assert_property_filter_type_supported(prop)
    return match_property(prop, properties, property_matching_version, timezone)


def is_condition_match(
    feature_flag,
    distinct_id,
    condition,
    properties,
    cohort_properties,
    flags_by_key=None,
    evaluation_cache=None,
    *,
    bucketing_value,
    device_id=None,
    property_matching_version: int = 1,
    timezone: Optional[datetime.tzinfo] = None,
    _evaluation_context=None,
    _condition_aggregation=_NOT_SUPPLIED,
) -> ConditionMatch:
    if len(condition.get("properties") or []) > 0:
        if not _match_condition_properties(
            feature_flag,
            distinct_id,
            condition,
            properties,
            cohort_properties,
            flags_by_key,
            evaluation_cache,
            device_id,
            property_matching_version,
            timezone,
            _evaluation_context,
            _condition_aggregation,
        ):
            return ConditionMatch.NO_MATCH

    return _match_rollout(feature_flag, condition, bucketing_value)


def _match_rollout(feature_flag, condition, bucketing_value) -> ConditionMatch:
    # Property filters (if any) matched; only the rollout check remains. A failure here means
    # the user was targeted but excluded by rollout — the server-side engine's OutOfRolloutBound.
    rollout_percentage = condition.get("rollout_percentage")
    if rollout_percentage is not None and _hash(
        feature_flag["key"], bucketing_value
    ) > (rollout_percentage / 100):
        return ConditionMatch.OUT_OF_ROLLOUT_BOUND

    return ConditionMatch.MATCH


def _match_condition_properties(
    feature_flag,
    distinct_id,
    condition,
    properties,
    cohort_properties,
    flags_by_key,
    evaluation_cache,
    device_id,
    property_matching_version,
    timezone,
    _evaluation_context,
    condition_aggregation=_NOT_SUPPLIED,
) -> bool:
    # Filters in a condition have no defined order, so an inconclusive filter does
    # not stop the loop: a later filter can still rule the condition out or carry a
    # higher-precedence reason.
    inconclusive_reason: Optional[UnresolvedFlagReason] = None
    condition_error: Optional[RequiresServerEvaluation | _DeferredRegex] = None
    for prop in condition.get("properties"):
        try:
            matches = _match_condition_filter(
                prop,
                properties,
                cohort_properties,
                flags_by_key,
                evaluation_cache,
                distinct_id,
                device_id=device_id,
                property_matching_version=property_matching_version,
                timezone=timezone,
                _evaluation_context=_evaluation_context,
                _condition_aggregation=condition_aggregation,
                _routes_filter=True,
            )
        except RequiresServerEvaluation as e:
            # Fall back to the server only when this is the first filter that could
            # not be checked, as when the loop stopped there. After another
            # inconclusive filter, later conditions must still be able to resolve
            # the flag locally.
            if inconclusive_reason is None:
                condition_error = e
            inconclusive_reason = _pick_unresolved_reason(inconclusive_reason, e.reason)
            continue
        except InconclusiveMatchError as e:
            if isinstance(e, _DeferredRegex) and condition_error is None:
                condition_error = e
            inconclusive_reason = _pick_unresolved_reason(inconclusive_reason, e.reason)
            continue
        except Exception:
            # After an inconclusive filter, an unexpected error ends the condition
            # as inconclusive, so later conditions can still resolve the flag.
            if inconclusive_reason is None:
                raise
            break
        if not matches:
            return False

    _raise_condition_errors(feature_flag, condition_error, inconclusive_reason)
    return True


def _raise_condition_errors(feature_flag, condition_error, inconclusive_reason):
    if condition_error is not None:
        condition_error.reason = inconclusive_reason
        raise condition_error
    if inconclusive_reason is not None:
        raise InconclusiveMatchError(
            f"Can't determine if a condition of flag {feature_flag.get('key')} matches",
            reason=inconclusive_reason,
        )


# Raised when an operator passes the PROPERTY_OPERATORS gate but has no dispatch
# branch in match_property. Distinct from the unknown-operator rejection at the top
# of the function so the dispatch-completeness test can tell the two apart.
_UNHANDLED_OPERATOR_MESSAGE = "has no match_property branch"
_ASCII_LOWER_TRANSLATION = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"
)


# The value helpers below convert both filter values and values from the evaluation
# call. ``reason`` names the owner of the value: UNSUPPORTED_DEFINITION for a filter
# value, MISSING_CONTEXT for a value the call passed.
def _format_json_float(value: float, reason: UnresolvedFlagReason) -> str:
    if not math.isfinite(value):
        raise InconclusiveMatchError(
            "Non-finite property values cannot be represented by the flags service",
            reason=reason,
        )

    representation = repr(value)
    if "e" not in representation:
        return representation

    mantissa, exponent_text = representation.split("e")
    exponent = int(exponent_text)
    if -6 < exponent < 0:
        return format(Decimal(representation), "f")

    sign = "+" if exponent >= 0 else ""
    return f"{mantissa}e{sign}{exponent}"


def _json_value_to_string(value, reason: UnresolvedFlagReason) -> str:
    if isinstance(value, list):
        return (
            "[" + ",".join(_json_value_to_string(item, reason) for item in value) + "]"
        )
    if isinstance(value, dict):
        return _json_object_to_string(value, reason)

    return _json_scalar_to_string(value, reason)


def _json_scalar_to_string(value, reason: UnresolvedFlagReason) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _format_json_float(value, reason)
    raise InconclusiveMatchError(
        f"Property value of type {type(value).__name__} is not JSON-compatible",
        reason=reason,
    )


def _json_object_to_string(value: dict, reason: UnresolvedFlagReason) -> str:
    if not all(isinstance(key, str) for key in value):
        raise InconclusiveMatchError(
            "Property object keys must be strings for local evaluation",
            reason=reason,
        )
    items = (
        f"{json.dumps(key, ensure_ascii=False)}:{_json_value_to_string(value[key], reason)}"
        for key in sorted(value)
    )
    return "{" + ",".join(items) + "}"


def _is_usable_group_key(value) -> bool:
    """A usable group key is a non-empty string or a number. Anything else,
    including an omitted group type, counts as no group key."""
    if isinstance(value, str):
        return value != ""
    return isinstance(value, numbers.Number) and not isinstance(value, bool)


def _group_key_to_string(value) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, bool) and isinstance(value, numbers.Integral):
        return str(int(value))
    if isinstance(value, float):
        return _json_value_to_string(value, UnresolvedFlagReason.MISSING_CONTEXT)
    raise InconclusiveMatchError(
        "Group keys must be strings or finite numbers",
        reason=UnresolvedFlagReason.MISSING_CONTEXT,
    )


def _value_to_string(value, reason: UnresolvedFlagReason) -> str:
    if isinstance(value, str):
        return value
    return _json_value_to_string(value, reason)


def _ascii_lower(value, reason: UnresolvedFlagReason) -> str:
    return _value_to_string(value, reason).translate(_ASCII_LOWER_TRANSLATION)


def _is_truthy_or_falsy_property_value(value) -> bool:
    if isinstance(value, bool):
        return True
    if isinstance(value, str):
        return value.lower() in ("true", "false")
    if isinstance(value, list):
        return all(_is_truthy_or_falsy_property_value(item) for item in value)
    return False


def _is_truthy_property_value(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.lower() == "true"
    if isinstance(value, list):
        return all(_is_truthy_property_value(item) for item in value)
    return False


_NUMERIC_STRING_PATTERN = re.compile(
    r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
)


def _parse_numeric_value(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    if isinstance(value, str) and not _NUMERIC_STRING_PATTERN.fullmatch(value):
        return None
    try:
        parsed = float(value)
    except (ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) else None


class _RegexMetadata(NamedTuple):
    regex: re.Pattern[str]
    uses_shorthand_class: bool
    uses_space_class: bool
    uses_end_anchor: bool
    uses_quantifier_or_alternation: bool


# The flags service rejects a pattern whose compiled program exceeds its regex engine's
# size limit, as `\w{210}` does. It accepts 208 copies of `[\w\s]`, the largest class
# kept local, and over 87,000 of an ASCII class such as `[a-zA-Z0-9._%+-]`. So a class
# that can match a non-ASCII character (`.`, a shorthand class or a negated class)
# costs 100, any other atom costs 1, and a pattern stays local while its atoms,
# multiplied out by counted repetitions and summed over alternatives, cost at most
# 10,000. Any mix then stays under half of the limit.
_REGEX_UNICODE_CLASS_COST = 100
_REGEX_EXPANSION_BUDGET = 10_000
# The service's fancy-regex parser rejects the 64th nested group.
_REGEX_MAX_GROUP_DEPTH = 63


def _defer_regex() -> NoReturn:
    raise _DeferredRegex(
        "Regex requires server evaluation",
        reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
    )


class _RegexTranslator:
    """Scan Python/Rust shared syntax, retaining the metadata needed at match time."""

    def __init__(self, pattern: str) -> None:
        self.pattern = pattern
        self.translated: list[str] = []
        self.class_start: Optional[int] = None
        self.class_cost = 1
        self.previous = ""
        # What each open group, and the group closed last, holds at any depth:
        # "quantifier", "assertion" or "alternation".
        self.open_groups: list[set[str]] = []
        self.closed_group: set[str] = set()
        # The expansion cost of the pattern and of each open group, and of the atom
        # or group that a quantifier would repeat.
        self.costs = [0]
        self.last_cost = 0
        self.uses_shorthand_class = False
        self.uses_space_class = False
        self.uses_end_anchor = False
        self.uses_quantifier_or_alternation = False
        self.index = 0

    def translate(self) -> str:
        while self.index < len(self.pattern):
            character = self.pattern[self.index]
            # Each engine reads non-ASCII pattern text with its own Unicode tables.
            if not character.isascii():
                _defer_regex()
            if self.class_start is None:
                self._scan_group(character)
            self._translate_character(character)
            self.index += 1
        return "".join(self.translated)

    def _scan_group(self, character: str) -> None:
        self.uses_end_anchor |= character == "$"
        self.uses_quantifier_or_alternation |= character in "*+?{|"
        if character == "(":
            if len(self.open_groups) >= _REGEX_MAX_GROUP_DEPTH:
                _defer_regex()
            self.open_groups.append(set())
        elif character == ")":
            self.closed_group = self.open_groups.pop() if self.open_groups else set()
            if self.open_groups:
                self.open_groups[-1] |= self.closed_group
        elif character in "*+?{":
            if self.previous == ")":
                self._assert_group_repeatable(character)
            self._mark_open_group("quantifier")
        elif character in "^$":
            self._mark_open_group("assertion")
        elif character == "|":
            self._mark_open_group("alternation")

    def _mark_open_group(self, holds: str) -> None:
        if self.open_groups:
            self.open_groups[-1].add(holds)

    def _assert_group_repeatable(self, quantifier: str) -> None:
        # Strict anchors can turn nested repetition into expensive backtracking, and a
        # repeated assertion is evaluated differently. Python's backtracking also takes
        # exponential time on a repeated alternation whose alternatives overlap.
        if self.closed_group & {"quantifier", "assertion"} or (
            "alternation" in self.closed_group and quantifier != "?"
        ):
            _defer_regex()

    def _translate_character(self, character: str) -> None:
        if character == "\\":
            self._translate_escape()
        elif character == "[":
            if self.class_start is not None:
                _defer_regex()
            self.class_start = self.index
            # A negated class also holds every non-ASCII character.
            negated = self.pattern[self.index + 1 : self.index + 2] == "^"
            self.class_cost = _REGEX_UNICODE_CLASS_COST if negated else 1
            self.translated.append(character)
        elif character == "]" and self.class_start is not None:
            self._close_class()
        elif self.class_start is not None:
            self._translate_class_character(character)
        else:
            self._translate_outside_class(character)

    def _translate_escape(self) -> None:
        self.index += 1
        if self.index == len(self.pattern):
            self.translated.append("\\")
            return
        escaped = self.pattern[self.index]
        if escaped == "x":
            self._translate_hex_escape()
            return
        if escaped in "bB<>" and self.class_start is None:
            # Even short ASCII word-boundary searches can exceed the service's step limit.
            _defer_regex()
        self._assert_escape_supported(escaped)
        shorthand = escaped in "dDsSwW"
        self.uses_shorthand_class |= shorthand
        self.uses_space_class |= escaped in "sS"
        self.translated.append("\\" + escaped)
        cost = _REGEX_UNICODE_CLASS_COST if shorthand else 1
        if self.class_start is None:
            self._add_atom(cost)
        else:
            self.class_cost = max(self.class_cost, cost)
        self.previous = "literal"

    def _translate_hex_escape(self) -> None:
        digits = self.pattern[self.index + 1 : self.index + 3]
        if (
            len(digits) != 2
            or any(c not in "0123456789abcdefABCDEF" for c in digits)
            or int(digits, 16) > 0x7F
        ):
            _defer_regex()
        self.translated.append("\\x" + digits)
        # The outer scan advances the last character of the escape.
        self.index += 2
        if self.class_start is None:
            self._add_atom(1)
        self.previous = "literal"

    def _assert_escape_supported(self, escaped: str) -> None:
        if escaped not in "dDsSwWbfnrt":
            if not (0x20 <= ord(escaped) <= 0x7E and not escaped.isalnum()):
                _defer_regex()
            if self.class_start is not None and escaped not in r"\-[]^.$*+?(){}|":
                _defer_regex()

    def _close_class(self) -> None:
        assert self.class_start is not None
        content_start = self.class_start + (
            2 if self.pattern[self.class_start + 1 : self.class_start + 2] == "^" else 1
        )
        if self.index == content_start:
            _defer_regex()
        self.class_start = None
        self._add_atom(self.class_cost)
        self.previous = "literal"
        self.translated.append("]")

    def _translate_class_character(self, character: str) -> None:
        if self.pattern[self.index : self.index + 2] in ("&&", "--", "~~"):
            _defer_regex()
        # Rust and Python disagree on shorthand endpoints in ranges.
        if (
            character == "-"
            and self.index + 1 < len(self.pattern)
            and self.pattern[self.index + 1] != "]"
        ):
            self._assert_range_supported()
        self.translated.append(character)

    def _assert_range_supported(self) -> None:
        if self.pattern[self.index + 1 : self.index + 3] in (
            r"\d",
            r"\D",
            r"\s",
            r"\S",
            r"\w",
            r"\W",
        ) or (
            self.index >= 2
            and self.pattern[self.index - 2] == "\\"
            and self.pattern[self.index - 1] in "dDsSwW"
        ):
            _defer_regex()

    def _translate_outside_class(self, character: str) -> None:
        if character == "(" and self.pattern[self.index + 1 : self.index + 2] == "?":
            if self.pattern[self.index + 2 : self.index + 3] != ":":
                _defer_regex()
            self.translated.append("(?:")
            self.index += 2
            self.previous = "("
            self.costs.append(0)
        elif character == "{":
            self._translate_repetition()
        else:
            self._translate_literal_or_quantifier(character)

    def _translate_repetition(self) -> None:
        repetition = re.match(r"\{([0-9]+)(?:,([0-9]*))?\}", self.pattern[self.index :])
        if repetition is None or self.previous in (
            "",
            "|",
            "(",
            "^",
            "$",
            "empty group",
            "quantifier",
        ):
            _defer_regex()
        if any(len(n) > 10 or int(n) > 0xFFFFFFFF for n in repetition.groups() if n):
            _defer_regex()
        low, high = repetition.groups()
        # `{n,}` compiles n copies and a loop, and `{n,m}` up to m copies.
        copies = int(low) + 1 if high == "" else max(int(low), int(high or 0))
        self._add_cost(self.last_cost * max(copies - 1, 0))
        self.translated.append(repetition.group())
        self.index += len(repetition.group()) - 1
        if self.pattern[self.index + 1 : self.index + 2] in ("+", "{"):
            _defer_regex()
        self.previous = "quantifier"

    def _translate_literal_or_quantifier(self, character: str) -> None:
        if character in "*+?":
            if self.previous in ("^", "$", "empty group") or self.pattern[
                self.index + 1 : self.index + 2
            ] in ("+", "{"):
                _defer_regex()
            self.previous = "quantifier"
        else:
            self.previous = (
                "empty group"
                if character == ")" and self.previous in ("(", "empty group")
                else character
            )
            self._count_atom(character)
        # Python's $ also matches before a final newline; Rust's default $ is strict.
        self.translated.append(r"\Z" if character == "$" else character)

    def _count_atom(self, character: str) -> None:
        if character == "(":
            self.costs.append(0)
        elif character == ")":
            # An unbalanced parenthesis is invalid in both engines.
            self._add_atom(self.costs.pop() + 1 if len(self.costs) > 1 else 0)
        elif character in "|^$":
            self.last_cost = 0
        else:
            self._add_atom(_REGEX_UNICODE_CLASS_COST if character == "." else 1)

    def _add_atom(self, cost: int) -> None:
        self.last_cost = cost
        self._add_cost(cost)

    def _add_cost(self, cost: int) -> None:
        self.costs[-1] += cost
        if self.costs[-1] > _REGEX_EXPANSION_BUDGET:
            _defer_regex()


class _RegexStatus(Enum):
    INVALID = "invalid"
    DEFERRED = "deferred"


@_lru_cache(maxsize=256)
def _classify_regex(pattern: str) -> _RegexMetadata | _RegexStatus:
    """Cache deterministic pattern classifications, including translator limits."""
    # Successful re compilation alone does not establish Rust/fancy-regex compatibility.
    translator = _RegexTranslator(pattern)
    try:
        translated = translator.translate()
    except _DeferredRegex:
        return _RegexStatus.DEFERRED
    try:
        regex = re.compile(translated)
    except re.error:
        return _RegexStatus.INVALID
    except Exception as error:
        raise _DeferredRegex(
            "Regex compilation requires server evaluation",
            reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        ) from error

    return _RegexMetadata(
        regex,
        translator.uses_shorthand_class,
        translator.uses_space_class,
        translator.uses_end_anchor,
        translator.uses_quantifier_or_alternation,
    )


def _compile_regex(pattern: str) -> Optional[_RegexMetadata]:
    result = _classify_regex(pattern)
    if result is _RegexStatus.DEFERRED:
        _defer_regex()
    if result is _RegexStatus.INVALID:
        return None
    return result


def _match_regex(pattern: str, value: str) -> Optional[bool]:
    """Return None for invalid shared syntax; raise inconclusive for unsupported cases."""
    if pattern == "":
        return True
    metadata = _compile_regex(pattern)
    if metadata is None:
        return None
    regex = metadata.regex

    _assert_regex_value_supported(metadata, value)
    try:
        return regex.search(value) is not None
    except Exception as error:
        raise _DeferredRegex(
            "Regex execution requires server evaluation",
            reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        ) from error


def _assert_regex_value_supported(metadata: _RegexMetadata, value: str) -> None:
    # Tightening $ can expose backtracking on a final LF, including repeated alternatives.
    if (
        metadata.uses_end_anchor
        and metadata.uses_quantifier_or_alternation
        and value.endswith("\n")
    ):
        _defer_regex()

    # Each engine reads the shorthand class membership of a non-ASCII character from
    # its own Unicode tables. Python's whitespace also adds U+001C..U+001F.
    if not value.isascii():
        _assert_regex_unicode_supported(metadata, value)
    if metadata.uses_space_class and any(c in value for c in "\x1c\x1d\x1e\x1f"):
        _defer_regex()


def _assert_regex_unicode_supported(metadata: _RegexMetadata, value: str) -> None:
    if metadata.uses_shorthand_class or any(0xD800 <= ord(c) <= 0xDFFF for c in value):
        _defer_regex()


_TEXT_OPERATORS = (
    "icontains",
    "not_icontains",
    "starts_with",
    "not_starts_with",
    "ends_with",
    "not_ends_with",
)


def _parse_numeric_filter(value) -> float:
    parsed_value = _parse_numeric_value(value)
    if parsed_value is None:
        raise InconclusiveMatchError(
            "The numeric condition is not a finite number",
            reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        )
    return parsed_value


def _parse_date_filter(value) -> datetime.datetime:
    try:
        parsed_date = relative_date_parse_for_feature_flag_matching(str(value))

        if not parsed_date:
            parsed_date = parse_datetime(str(value))
            parsed_date = convert_to_datetime_aware(parsed_date)
    except Exception as e:
        raise InconclusiveMatchError(
            "The date set on the flag is not a valid format",
            reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        ) from e

    if not parsed_date:
        raise InconclusiveMatchError(
            "The date set on the flag is not a valid format",
            reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        )
    return parsed_date


@_lru_cache(maxsize=1024)
def _assert_date_filter_supported(value: str) -> None:
    """Cache only valid filter values; lru_cache does not keep exceptions. Matching
    still parses each time, so relative dates resolve against the current time."""
    _parse_date_filter(value)


def _parse_semver_filter(operator, value) -> Any:
    """Return the version sort key for a comparison operator, or a parsed
    requirement for a range operator."""
    if value is None:
        raise InconclusiveMatchError(
            f"Flag semver value '{value}' is not valid for operator {operator}",
            reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        )
    text = _value_to_string(value, UnresolvedFlagReason.UNSUPPORTED_DEFINITION)
    if operator in SEMVER_COMPARISON_OPERATORS:
        parsed = _parse_version(text)
        if parsed is None:
            raise InconclusiveMatchError(
                f"Flag semver value '{value}' is not valid for operator {operator}",
                reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
            )
        return _version_key(parsed)
    if operator == "semver_wildcard":
        version = _trim_version(text)
        parts = (_strip_leading_zeros(part) for part in version.split("."))
        requirement = _parse_requirement(".".join(parts).replace("*", "x"), None)
    elif operator in ("semver_tilde", "semver_caret"):
        parsed = _parse_version(text)
        requirement = (
            _Requirement(
                operator[len("semver_") :],
                parsed.major,
                parsed.minor,
                parsed.patch,
                parsed.pre,
            )
            if parsed is not None
            else None
        )
    else:
        _raise_unhandled_operator(operator)
    if requirement is None:
        raise InconclusiveMatchError(
            f"Flag semver value '{value}' is not valid for operator {operator}",
            reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        )
    return requirement


def _assert_filter_supported(property, timezone: Optional[datetime.tzinfo]) -> None:
    """Raise an unsupported_definition error when local evaluation can't use a
    property filter, whatever the call passes: an unknown operator, or a filter
    value the operator can't parse in the project's timezone."""
    operator = property.get("operator") or "exact"
    value = property.get("value")
    if operator not in PROPERTY_OPERATORS:
        raise InconclusiveMatchError(
            f"Unknown operator {operator}",
            reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        )
    if operator in ("exact", "is_not"):
        for item in value if isinstance(value, list) else [value]:
            _value_to_string(item, UnresolvedFlagReason.UNSUPPORTED_DEFINITION)
    elif operator in _TEXT_OPERATORS:
        _value_to_string(value, UnresolvedFlagReason.UNSUPPORTED_DEFINITION)
    elif operator in ("icontains_multi", "not_icontains_multi"):
        if not isinstance(value, list):
            raise InconclusiveMatchError(
                f"Operator {operator} requires a list condition value",
                reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
            )
        for item in value:
            _value_to_string(item, UnresolvedFlagReason.UNSUPPORTED_DEFINITION)
    else:
        _assert_parsed_filter_supported(operator, value, timezone)


def _assert_parsed_filter_supported(
    operator, value, timezone: Optional[datetime.tzinfo]
) -> None:
    if operator in ("regex", "not_regex"):
        pattern = str(value)
        if pattern:
            _compile_regex(pattern)
    elif operator in NUMERIC_OPERATORS:
        _parse_numeric_filter(value)
    elif operator in DATE_OPERATORS and timezone is not None:
        _parse_date_filter_in_timezone(value, timezone)
    elif operator in DATE_OPERATORS:
        _assert_date_filter_supported(str(value))
    elif operator in SEMVER_OPERATORS:
        _parse_semver_filter(operator, value)


def match_property(
    property,
    property_values,
    property_matching_version: int = 1,
    timezone: Optional[datetime.tzinfo] = None,
) -> bool:
    try:
        return _match_property_value(
            property, property_values, property_matching_version, timezone
        )
    except InconclusiveMatchError as e:
        # An unusable filter outranks missing context, so check the filter before
        # blaming the context.
        if e.reason == UnresolvedFlagReason.MISSING_CONTEXT:
            _assert_filter_supported(property, timezone)
        raise


def _match_property_value(
    property,
    property_values,
    property_matching_version: int,
    timezone: Optional[datetime.tzinfo],
) -> bool:
    # only looks for matches where key exists in override_property_values
    key = property.get("key")
    operator = property.get("operator") or "exact"
    value = property.get("value")

    if operator not in PROPERTY_OPERATORS:
        raise InconclusiveMatchError(
            f"Unknown operator {operator}",
            reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        )

    override_value = property_values.get(key, _NOT_SUPPLIED)
    if type(override_value) is _KnownAbsent and not override_value.applies_to(property):
        override_value = override_value.replaced_value
    if type(override_value) is _KnownAbsent:
        # Like the flags service, resolve without parsing, compiling or
        # validating a present condition value. A null value reads as omitted.
        if value is None and operator not in ("is_set", "is_not_set"):
            raise InconclusiveMatchError(
                f"Operator {operator} has no condition value",
                reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
            )
        return operator in _KNOWN_ABSENT_MATCHING_OPERATORS

    if override_value is _NOT_SUPPLIED:
        raise InconclusiveMatchError(
            "can't match properties without a given property value",
            reason=UnresolvedFlagReason.MISSING_CONTEXT,
        )

    if operator in ("is_set", "is_not_set"):
        return operator == "is_set"

    if operator in NUMERIC_OPERATORS:
        return _match_numeric_property(operator, value, override_value)

    if _is_unmatchable_null(operator, override_value):
        return False

    if operator in ("exact", "is_not"):
        matched = _match_exact_property(
            value, override_value, property_matching_version
        )
        return matched if operator == "exact" else not matched

    return _match_scalar_property(operator, value, override_value, timezone)


def _is_unmatchable_null(operator, override_value) -> bool:
    return (
        operator not in NONE_VALUES_ALLOWED_OPERATORS
        and operator not in STRING_OPERATORS
        and operator != "exact"
        and override_value is None
    )


def _match_numeric_property(operator, value, override_value) -> bool:
    parsed_value = _parse_numeric_filter(value)
    parsed_override = _parse_numeric_value(override_value)
    if parsed_override is None:
        return False
    if operator == "gt":
        return parsed_override > parsed_value
    if operator == "gte":
        return parsed_override >= parsed_value
    if operator == "lt":
        return parsed_override < parsed_value
    return parsed_override <= parsed_value


def _match_exact_property(value, override_value, property_matching_version) -> bool:
    override_string = _value_to_string(
        override_value, UnresolvedFlagReason.MISSING_CONTEXT
    ).lower()
    # Empty filters retain recursive truthiness in both matching modes.
    if value == []:
        return _is_truthy_property_value(override_value)
    if property_matching_version != 2 and _is_truthy_or_falsy_property_value(value):
        return _is_truthy_property_value(value) == _is_truthy_property_value(
            override_value
        )

    if isinstance(value, list):
        return override_string in [
            _value_to_string(
                candidate, UnresolvedFlagReason.UNSUPPORTED_DEFINITION
            ).lower()
            for candidate in value
        ]
    return (
        _value_to_string(value, UnresolvedFlagReason.UNSUPPORTED_DEFINITION).lower()
        == override_string
    )


def _match_text_property(operator, value, override_value) -> bool:
    property_string = _ascii_lower(override_value, UnresolvedFlagReason.MISSING_CONTEXT)
    filter_string = _ascii_lower(value, UnresolvedFlagReason.UNSUPPORTED_DEFINITION)

    if operator in ("icontains", "not_icontains"):
        matched = filter_string in property_string
    elif operator in ("starts_with", "not_starts_with"):
        matched = property_string.startswith(filter_string)
    else:
        matched = property_string.endswith(filter_string)

    return not matched if operator.startswith("not_") else matched


def _match_icontains_multi_property(operator, value, override_value) -> bool:
    if not isinstance(value, list):
        raise InconclusiveMatchError(
            f"Operator {operator} requires a list condition value",
            reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        )
    candidates = [
        _ascii_lower(item, UnresolvedFlagReason.UNSUPPORTED_DEFINITION)
        for item in value
    ]
    property_string = _ascii_lower(override_value, UnresolvedFlagReason.MISSING_CONTEXT)
    matched = any(candidate in property_string for candidate in candidates)
    return not matched if operator == "not_icontains_multi" else matched


def _match_regex_property(operator, value, override_value) -> bool:
    property_string = _value_to_string(
        override_value, UnresolvedFlagReason.MISSING_CONTEXT
    )
    regex_match = _match_regex(str(value), property_string)
    if regex_match is None:
        return False
    return not regex_match if operator == "not_regex" else regex_match


def _match_date_property(operator, value, override_value) -> bool:
    parsed_date = _parse_date_filter(value)

    if isinstance(override_value, datetime.datetime):
        override_date = convert_to_datetime_aware(override_value)
        return _compare_dates(operator, override_date, parsed_date)
    elif isinstance(override_value, datetime.date):
        return _compare_dates(operator, override_value, parsed_date.date())
    elif isinstance(override_value, str):
        try:
            override_date = parse_datetime(override_value)
            override_date = convert_to_datetime_aware(override_date)
            return _compare_dates(operator, override_date, parsed_date)
        except Exception:
            raise InconclusiveMatchError(
                "The date provided is not a valid format",
                reason=UnresolvedFlagReason.MISSING_CONTEXT,
            )
    else:
        raise InconclusiveMatchError(
            "The date provided must be a string or date object",
            reason=UnresolvedFlagReason.MISSING_CONTEXT,
        )


def _compare_dates(operator, override_date, parsed_date) -> bool:
    if operator == "is_date_before":
        return override_date < parsed_date
    return override_date > parsed_date


def _match_date_property_in_timezone(
    operator, value, override_value, timezone: datetime.tzinfo
) -> bool:
    """Compare dates as instants, with the dates without an offset and the relative
    dates of both sides read in the project's timezone."""
    parsed_date = _parse_date_filter_in_timezone(value, timezone)
    override_date = _property_date_in_timezone(override_value, timezone)
    return _compare_dates(operator, override_date, parsed_date)


def _parse_date_filter_in_timezone(
    value, timezone: datetime.tzinfo
) -> datetime.datetime:
    text = str(value)
    try:
        now = datetime.datetime.now(timezone).replace(tzinfo=None)
        instant = _instant_in_timezone(
            _count_back(text, now) or parse_datetime(text), timezone
        )
    except Exception as e:
        raise InconclusiveMatchError(
            "The date set on the flag is not a valid format",
            reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        ) from e
    if instant is None:
        raise InconclusiveMatchError(
            "The date set on the flag is a time that the project's timezone skips",
            reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        )
    return instant


def _property_date_in_timezone(value, timezone: datetime.tzinfo) -> datetime.datetime:
    """The instant a date property holds, when the project's timezone is known.

    A remote evaluation sends a ``date`` or ``datetime`` as its ISO 8601 text, so one
    without a timezone is read as that text is: as a wall clock in the project's
    timezone, a ``date`` at midnight.
    """
    if not isinstance(value, (str, datetime.date)):
        raise InconclusiveMatchError(
            "The date provided must be a string or date object",
            reason=UnresolvedFlagReason.MISSING_CONTEXT,
        )
    # The flags service reads a number in a string as Unix seconds, where the parser
    # would read "20240601" as a date, so the service decides.
    if isinstance(value, str) and _is_number_text(value):
        raise InconclusiveMatchError(
            "The date provided is a number, which the flags service reads as Unix seconds",
            reason=UnresolvedFlagReason.MISSING_CONTEXT,
        )
    try:
        if isinstance(value, str):
            value = parse_datetime(value)
        elif not isinstance(value, datetime.datetime):
            value = datetime.datetime.combine(value, datetime.time())
        instant = _instant_in_timezone(value, timezone)
    except Exception:
        raise InconclusiveMatchError(
            "The date provided is not a valid format",
            reason=UnresolvedFlagReason.MISSING_CONTEXT,
        )
    if instant is None:
        raise InconclusiveMatchError(
            "The date provided is a time that the project's timezone skips",
            reason=UnresolvedFlagReason.MISSING_CONTEXT,
        )
    return instant


def _is_number_text(value: str) -> bool:
    try:
        float(value)
    except ValueError:
        return False
    return True


def _instant_in_timezone(
    value: datetime.datetime, timezone: datetime.tzinfo
) -> Optional[datetime.datetime]:
    """A datetime with a timezone as it is, and one without as a wall clock in
    ``timezone``. A wall clock that occurs twice there is its earlier instant, and
    one that does not occur there, in a spring-forward gap, gives None."""
    if value.tzinfo is not None:
        return value
    # In UTC, so that a comparison with a datetime in the same zone uses the instant.
    instant = value.replace(tzinfo=timezone, fold=0).astimezone(datetime.timezone.utc)
    # A wall clock in a gap does not come back from its instant. This holds for a
    # tzinfo that ignores fold too.
    if instant.astimezone(timezone).replace(tzinfo=None) != value:
        return None
    return instant


def _match_semver_property(operator, value, override_value) -> bool:
    flag_semver = _parse_semver_filter(operator, value)
    try:
        override_text = _value_to_string(
            override_value, UnresolvedFlagReason.MISSING_CONTEXT
        )
    except InconclusiveMatchError:
        override_text = str(override_value)
    override_parsed = _parse_version(override_text)
    if override_parsed is None:
        return False

    if operator in SEMVER_RANGE_OPERATORS:
        return _satisfies(override_parsed, flag_semver)
    override_key = _version_key(override_parsed)
    if operator == "semver_eq":
        return override_key == flag_semver
    if operator == "semver_neq":
        return override_key != flag_semver
    if operator == "semver_gt":
        return override_key > flag_semver
    if operator == "semver_gte":
        return override_key >= flag_semver
    if operator == "semver_lt":
        return override_key < flag_semver
    if operator == "semver_lte":
        return override_key <= flag_semver
    return _raise_unhandled_operator(operator)


def _match_scalar_property(operator, value, override_value, timezone) -> bool:
    if operator in _TEXT_OPERATORS:
        return _match_text_property(operator, value, override_value)
    if operator in ("icontains_multi", "not_icontains_multi"):
        return _match_icontains_multi_property(operator, value, override_value)
    if operator in ("regex", "not_regex"):
        return _match_regex_property(operator, value, override_value)
    if operator in DATE_OPERATORS and timezone is not None:
        return _match_date_property_in_timezone(
            operator, value, override_value, timezone
        )
    if operator in DATE_OPERATORS:
        return _match_date_property(operator, value, override_value)
    if operator in SEMVER_OPERATORS:
        return _match_semver_property(operator, value, override_value)
    return _raise_unhandled_operator(operator)


def _raise_unhandled_operator(operator) -> NoReturn:
    # Unreachable: all operators in PROPERTY_OPERATORS are handled above,
    # and unknown operators are rejected at the top of _match_property_value.
    raise InconclusiveMatchError(
        f"Operator {operator} {_UNHANDLED_OPERATOR_MESSAGE}",
        reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
    )


_COHORT_OPERATORS = ("exact", "in", "not_in")


def match_cohort(
    property,
    property_values,
    cohort_properties,
    flags_by_key=None,
    evaluation_cache=None,
    distinct_id=None,
    device_id=None,
    property_matching_version: int = 1,
    timezone: Optional[datetime.tzinfo] = None,
    *,
    _evaluation_context=None,
    _condition_aggregation=_NOT_SUPPLIED,
) -> bool:
    # Cohort properties are in the form of property groups like this:
    # {
    #     "cohort_id": {
    #         "type": "AND|OR",
    #         "values": [{
    #            "key": "property_name", "value": "property_value"
    #        }]
    #     }
    # }
    cohort_id = str(property.get("value"))
    if cohort_id not in cohort_properties:
        raise RequiresServerEvaluation(
            f"cohort {cohort_id} not found in local cohorts - likely a static cohort that requires server evaluation"
        )

    # Check the operator before the members, so an unsupported operator outranks a
    # member that is only missing context.
    operator = property.get("operator") or "exact"
    if operator not in _COHORT_OPERATORS:
        raise InconclusiveMatchError(
            f"Unsupported cohort operator: {operator}",
            reason=UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        )

    property_group = cohort_properties[cohort_id]
    matches = match_property_group(
        property_group,
        property_values,
        cohort_properties,
        flags_by_key,
        evaluation_cache,
        distinct_id,
        device_id=device_id,
        property_matching_version=property_matching_version,
        timezone=timezone,
        _evaluation_context=_evaluation_context,
        _condition_aggregation=_condition_aggregation,
    )
    return not matches if operator == "not_in" else matches


def _is_nested_property_group(prop) -> bool:
    """Whether a cohort group entry is itself a property group, not a filter."""
    return prop == {} or "values" in prop or prop.get("type") in ("AND", "OR")


def match_property_group(
    property_group,
    property_values,
    cohort_properties,
    flags_by_key=None,
    evaluation_cache=None,
    distinct_id=None,
    device_id=None,
    property_matching_version: int = 1,
    timezone: Optional[datetime.tzinfo] = None,
    *,
    _evaluation_context=None,
    _condition_aggregation=_NOT_SUPPLIED,
) -> bool:
    is_and, properties = _get_property_group_values(property_group)
    if not properties:
        return True

    decisive_result = None
    inconclusive_reason: Optional[UnresolvedFlagReason] = None
    error = InconclusiveMatchError

    for prop in properties:
        try:
            effective_match = _match_property_group_entry(
                prop,
                property_values,
                cohort_properties,
                flags_by_key,
                evaluation_cache,
                distinct_id,
                device_id,
                property_matching_version,
                timezone,
                _evaluation_context,
                _condition_aggregation,
            )
            if effective_match != is_and:
                decisive_result = effective_match
        except RequiresServerEvaluation as e:
            # Static/missing cohorts and malformed definitions always require server evaluation,
            # even when another branch would otherwise resolve the group locally.
            e.reason = _pick_unresolved_reason(inconclusive_reason, e.reason)
            raise
        except InconclusiveMatchError as e:
            log.debug(f"Failed to compute property {prop} locally: {e}")
            if isinstance(e, _DeferredRegex):
                error = _DeferredRegex
            inconclusive_reason = _pick_unresolved_reason(inconclusive_reason, e.reason)

    if decisive_result is not None:
        return decisive_result
    if inconclusive_reason is not None:
        raise error(
            "Can't match cohort without a given cohort property value",
            reason=inconclusive_reason,
        )

    # AND: every entry matched. OR: none matched.
    return is_and


def _get_property_group_values(property_group):
    # The backend serializes its canonical empty PropertyGroup as {}.
    if property_group == {}:
        return True, []
    if not isinstance(property_group, dict):
        raise RequiresServerEvaluation("Cohort property group must be an object")

    property_group_type = property_group.get("type")
    if property_group_type not in ("AND", "OR"):
        raise RequiresServerEvaluation("Cohort property group type must be AND or OR")
    is_and = property_group_type == "AND"
    properties = property_group.get("values")
    if not isinstance(properties, list):
        raise RequiresServerEvaluation("Cohort property group values must be a list")
    return is_and, properties


def _match_property_group_entry(
    prop,
    property_values,
    cohort_properties,
    flags_by_key,
    evaluation_cache,
    distinct_id,
    device_id,
    property_matching_version,
    timezone,
    _evaluation_context,
    _condition_aggregation=_NOT_SUPPLIED,
):
    if not isinstance(prop, dict):
        raise RequiresServerEvaluation("Cohort property group entry must be an object")
    if _is_nested_property_group(prop):
        matches = match_property_group(
            prop,
            property_values,
            cohort_properties,
            flags_by_key,
            evaluation_cache,
            distinct_id,
            device_id=device_id,
            property_matching_version=property_matching_version,
            timezone=timezone,
            _evaluation_context=_evaluation_context,
            _condition_aggregation=_condition_aggregation,
        )
        negation = False
    else:
        # In a group condition a person leaf reads the person, as the flags service
        # does. Other leaves keep reading the condition's properties.
        if (
            _condition_aggregation is not _NOT_SUPPLIED
            and _condition_aggregation is not None
            and prop.get("type") == "person"
        ):
            property_values = _evaluation_context.person_properties
        matches = _match_condition_filter(
            prop,
            property_values,
            cohort_properties,
            flags_by_key,
            evaluation_cache,
            distinct_id,
            device_id=device_id,
            property_matching_version=property_matching_version,
            timezone=timezone,
            _evaluation_context=_evaluation_context,
            _condition_aggregation=_condition_aggregation,
        )
        negation = prop.get("negation", False)
    return matches != bool(negation)


def _get_definition_unresolved_reason(
    flag, flags_by_key, cohort_properties, group_type_mapping
) -> Optional[UnresolvedFlagReason]:
    """Return the unresolved reason that comes from the flag's definition alone, so
    it is known when definitions load. Matches the reason local evaluation reports
    for the same cause."""
    if not flag.get("active"):
        return None
    if flag.get("ensure_experience_continuity"):
        return UnresolvedFlagReason.EXPERIENCE_CONTINUITY
    flag_filters = flag.get("filters") or {}
    aggregation = flag_filters.get("aggregation_group_type_index")
    if aggregation is not None and not group_type_mapping.get(str(aggregation)):
        return UnresolvedFlagReason.UNSUPPORTED_DEFINITION
    if aggregation is not None and flag_filters.get("feature_enrollment") is True:
        return UnresolvedFlagReason.UNSUPPORTED_DEFINITION
    if _has_unsupported_condition(flag_filters, flags_by_key, cohort_properties):
        return UnresolvedFlagReason.UNSUPPORTED_DEFINITION
    return None


def _has_unsupported_condition(flag_filters, flags_by_key, cohort_properties) -> bool:
    flag_aggregation = flag_filters.get("aggregation_group_type_index")
    for condition in flag_filters.get("groups") or []:
        condition_aggregation = condition.get(
            "aggregation_group_type_index", flag_aggregation
        )
        for prop in condition.get("properties") or []:
            if _is_group_filter_without_group_type(prop, condition_aggregation):
                return True
            if _is_unsupported_property(prop, flags_by_key, cohort_properties, set()):
                return True
    return False


def _is_unsupported_property(
    prop, flags_by_key, cohort_properties, visited_cohort_ids
) -> bool:
    property_type = prop.get("type")
    if property_type == "flag":
        return _is_unsupported_dependency(prop, flags_by_key)
    if property_type != "cohort":
        try:
            _assert_property_filter_type_supported(prop)
            # Checked in UTC: a wall clock that the project's timezone skips is
            # found when the flag is evaluated.
            _assert_filter_supported(prop, None)
        except InconclusiveMatchError:
            return True
        return False
    cohort_id = str(prop.get("value"))
    if cohort_id not in cohort_properties:
        return True
    if (prop.get("operator") or "exact") not in _COHORT_OPERATORS:
        return True
    if cohort_id in visited_cohort_ids:
        return False
    visited_cohort_ids.add(cohort_id)
    return _is_unsupported_property_group(
        cohort_properties[cohort_id],
        flags_by_key,
        cohort_properties,
        visited_cohort_ids,
    )


def _is_unsupported_dependency(prop, flags_by_key) -> bool:
    # A malformed condition shape is a definitive local no-match, not a gap.
    if _flag_dependency_shape_problem(prop) is not None:
        return False
    dependency_chain = prop.get("dependency_chain")
    if not isinstance(dependency_chain, list) or not dependency_chain:
        return True
    return any(
        not flags_by_key.get(key) or not _is_config_version_1(flags_by_key[key])
        for key in dependency_chain
    )


def _is_unsupported_property_group(
    property_group, flags_by_key, cohort_properties, visited_cohort_ids
) -> bool:
    if property_group == {}:
        return False
    if not isinstance(property_group, dict):
        return True
    values = property_group.get("values")
    if property_group.get("type") not in ("AND", "OR") or not isinstance(values, list):
        return True
    for prop in values:
        if not isinstance(prop, dict):
            return True
        if _is_nested_property_group(prop):
            unsupported = _is_unsupported_property_group(
                prop, flags_by_key, cohort_properties, visited_cohort_ids
            )
        else:
            unsupported = _is_unsupported_property(
                prop, flags_by_key, cohort_properties, visited_cohort_ids
            )
        if unsupported:
            return True
    return False


def parse_datetime(value: str) -> datetime.datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    elif text.upper().endswith(" UTC"):
        text = text[:-4] + "+00:00"
    elif re.fullmatch(r"\d{4}", text):
        now = datetime.datetime.now()
        return datetime.datetime(int(text), now.month, now.day)

    text = re.sub(r" ([+-]\d{2}:\d{2})$", r"\1", text)
    return datetime.datetime.fromisoformat(text)


# Python's stdlib doesn't provide a calendar-aware month/year delta.
# Subtract one unit at a time and clamp the day after every step, so March 31
# minus two months is January 28 (through February 28), as the SDK spec requires.
def _subtract_months(dt: datetime.datetime, months: int) -> Optional[datetime.datetime]:
    current_index = dt.year * 12 + dt.month - 1
    month_index = current_index - months
    year = month_index // 12
    month = month_index % 12 + 1
    if not 1 <= year <= 9999:
        return None
    day = dt.day
    for index in range(current_index - 1, month_index - 1, -1):
        if day <= 28:  # Every month has at least 28 days, so nothing clamps further.
            break
        day = min(day, calendar.monthrange(index // 12, index % 12 + 1)[1])
    return dt.replace(year=year, month=month, day=day)


def _subtract_years(dt: datetime.datetime, years: int) -> Optional[datetime.datetime]:
    year = dt.year - years
    if not 1 <= year <= 9999:
        return None
    # The year before a leap year is never a leap year, so February 29 clamps on
    # the first step and stays on the 28th.
    day = 28 if years > 0 and (dt.month, dt.day) == (2, 29) else dt.day
    return dt.replace(year=year, day=day)


def relative_date_parse_for_feature_flag_matching(
    value: str,
) -> Optional[datetime.datetime]:
    return _count_back(value, datetime.datetime.now(datetime.timezone.utc))


def _count_back(value: str, now: datetime.datetime) -> Optional[datetime.datetime]:
    """The time a relative date such as ``-7d`` names, counted back from ``now`` on
    its clock, or None when ``value`` is not one."""
    regex = r"^-?(?P<number>[0-9]+)(?P<interval>[a-z])$"
    match = re.search(regex, value)
    parsed_dt = now
    if match:
        number = int(match.group("number"))

        if number >= 10_000:
            # Guard against overflow, disallow numbers greater than 10_000
            return None

        interval = match.group("interval")
        if interval == "h":
            parsed_dt = parsed_dt - datetime.timedelta(hours=number)
        elif interval == "d":
            parsed_dt = parsed_dt - datetime.timedelta(days=number)
        elif interval == "w":
            parsed_dt = parsed_dt - datetime.timedelta(weeks=number)
        elif interval == "m":
            return _subtract_months(parsed_dt, number)
        elif interval == "y":
            return _subtract_years(parsed_dt, number)
        else:
            return None

        return parsed_dt
    else:
        return None


_MAX_U64 = 2**64 - 1

# What the flags service trims from a version string: the Unicode White_Space
# characters. Python's str.strip() also trims U+001C to U+001F.
_WHITESPACE = "".join(
    map(
        chr,
        [*range(0x09, 0x0E), 0x20, 0x85, 0xA0, 0x1680, *range(0x2000, 0x200B)]
        + [0x2028, 0x2029, 0x202F, 0x205F, 0x3000],
    )
)
_SEMVER_INTEGER = "(?:0|[1-9][0-9]*)"
_SEMVER_PRE_RELEASE_PART = f"(?:{_SEMVER_INTEGER}|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
_SEMVER_PRE_RELEASE = rf"{_SEMVER_PRE_RELEASE_PART}(?:\.{_SEMVER_PRE_RELEASE_PART})*"
_SEMVER_BUILD = r"[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*"
_VERSION_PATTERN = re.compile(
    rf"({_SEMVER_INTEGER})\.({_SEMVER_INTEGER})\.({_SEMVER_INTEGER})"
    rf"(?:-({_SEMVER_PRE_RELEASE}))?(?:\+({_SEMVER_BUILD}))?"
)
# A version requirement: a version that may end early, or in wildcard components.
_REQUIREMENT_PATTERN = re.compile(
    rf"(?P<major>{_SEMVER_INTEGER})"
    rf"(?:(?P<any_minor>\.[xX*](?:\.[xX*])?)"
    rf"|\.(?P<minor>{_SEMVER_INTEGER})"
    rf"(?:(?P<any_patch>\.[xX*])"
    rf"|\.(?P<patch>{_SEMVER_INTEGER})"
    rf"(?:-(?P<pre>{_SEMVER_PRE_RELEASE}))?(?:\+{_SEMVER_BUILD})?)?)?"
)


class _Version(NamedTuple):
    major: int
    minor: int
    patch: int
    pre: str
    build: str


class _Requirement(NamedTuple):
    """A version range. ``major``, ``minor`` and ``patch`` are ``None`` where any
    number matches."""

    kind: str  # "tilde", "caret" or "wildcard"
    major: Optional[int]
    minor: Optional[int]
    patch: Optional[int]
    pre: str


def _is_u64(digits: str) -> bool:
    digits = digits.lstrip("0")
    return len(digits) <= 20 and int(digits or "0") <= _MAX_U64


def _trim_version(text: str) -> str:
    return (text[1:] if text.startswith("v") else text).strip(_WHITESPACE)


def _strip_leading_zeros(part: str) -> str:
    if not re.fullmatch("[0-9]+", part):
        return part
    return part.lstrip("0") or "0"


def _canonical_version(version: str) -> str:
    suffix = re.search("[-+]", version)
    core = version[: suffix.start()] if suffix else version
    parts = [_strip_leading_zeros(part) for part in core.split(".")]
    parts += ["0"] * (3 - len(parts))
    return ".".join(parts) + version[len(core) :]


def _parse_version(text: str) -> Optional[_Version]:
    """Read a version the way the flags service does, or ``None`` when it is not one.

    One leading lowercase ``v`` is dropped before trimming whitespace, missing minor
    or patch numbers default to 0, and leading zeros of ASCII numeric core components
    are stripped. Non-ASCII digits and invalid SemVer syntax return ``None``.
    """
    match = _VERSION_PATTERN.fullmatch(_canonical_version(_trim_version(text)))
    if match is None or not all(_is_u64(number) for number in match.group(1, 2, 3)):
        return None
    major, minor, patch = (int(number) for number in match.group(1, 2, 3))
    return _Version(major, minor, patch, match.group(4) or "", match.group(5) or "")


def _pre_release_key(pre: str) -> tuple[Any, ...]:
    """Order pre-releases: a release is above each of its pre-releases."""
    if pre == "":
        return (1,)
    # A numeric part is below a text part, and numeric parts compare as numbers.
    return (
        0,
        [
            (0, len(part), part) if part.isdigit() else (1, part)
            for part in pre.split(".")
        ],
    )


def _build_key(build: str) -> list[tuple[Any, ...]]:
    parts: list[tuple[Any, ...]] = []
    for part in build.split("."):
        if part == "" or part.isdigit():
            digits = part.lstrip("0")
            parts.append((0, len(digits), digits, len(part)))
        else:
            parts.append((1, part))
    return parts


def _version_key(version: _Version) -> tuple[Any, ...]:
    return (
        version.major,
        version.minor,
        version.patch,
        _pre_release_key(version.pre),
        _build_key(version.build),
    )


def _parse_requirement(text: str, kind: Optional[str]) -> Optional[_Requirement]:
    if kind is None and text in ("*", "x", "X"):
        return _Requirement("wildcard", None, None, None, "")
    match = _REQUIREMENT_PATTERN.fullmatch(text)
    if match is None:
        return None
    major, minor, patch = match.group("major", "minor", "patch")
    if not all(_is_u64(number) for number in (major, minor, patch) if number):
        return None
    if kind is None:
        # Without a wildcard the flags service reads a bare version as a caret range.
        wildcard = match.group("any_minor") or match.group("any_patch")
        kind = "wildcard" if wildcard else "caret"
    return _Requirement(
        kind,
        int(major),
        int(minor) if minor else None,
        int(patch) if patch else None,
        match.group("pre") or "",
    )


def _satisfies(version: _Version, requirement: _Requirement) -> bool:
    if not _in_range(version, requirement):
        return False
    # A pre-release matches only a range that names a pre-release of the same version.
    return version.pre == "" or (
        requirement.pre != "" and version[:3] == requirement[1:4]
    )


def _in_range(version: _Version, requirement: _Requirement) -> bool:
    kind, major, minor, patch, pre = requirement
    if major is None:
        return True
    if version.major != major:
        return False
    if kind == "wildcard":
        return (
            minor in (None, version.minor)
            and patch in (None, version.patch)
            and version.pre == pre
        )
    reached = _pre_release_key(version.pre) >= _pre_release_key(pre)
    if kind == "tilde":
        if minor is not None and version.minor != minor:
            return False
        if patch is not None and version.patch != patch:
            return version.patch > patch
        return reached
    # A caret range keeps the leftmost number that is not zero.
    if minor is None:
        return True
    if patch is None:
        return version.minor >= minor if major > 0 else version.minor == minor
    if major > 0:
        if version.minor != minor:
            return version.minor > minor
        if version.patch != patch:
            return version.patch > patch
    elif minor > 0:
        if version.minor != minor:
            return False
        if version.patch != patch:
            return version.patch > patch
    elif (version.minor, version.patch) != (minor, patch):
        return False
    return reached


def parse_semver(value: str) -> tuple:
    """Parse a semver string into a comparable (major, minor, patch) integer tuple.

    Matches the normalization of the flags service semver parser:
    - Strips one leading lowercase ``v`` prefix before trimming whitespace
    - Defaults missing minor/patch components to 0 (e.g., 1.2 -> 1.2.0)
    - Strips leading zeros from ASCII numeric core components (e.g., 3.08 -> 3.8.0)
    - Rejects non-ASCII digits, >3 core components, and invalid SemVer syntax
    Raises ValueError if parsing fails.
    """
    version = _parse_version(str(value))
    if version is None:
        raise ValueError(f"Invalid semver format: '{value}'")
    return (version.major, version.minor, version.patch)
