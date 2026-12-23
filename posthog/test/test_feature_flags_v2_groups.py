"""Local evaluation of config version 2 flags that are assigned by group.

Such a flag reads the key and the properties of the group that the caller passed for the
flag's group type, in place of the person's. These tests read flags through the public
client. ``test_feature_flags_v2`` and ``test_feature_flags_v2_dispatch`` replay the
contract's group corpus. Every flag, group and property here is invented.
"""

from __future__ import annotations

import copy
import datetime
import uuid
import warnings
from decimal import Decimal
from typing import Any, Dict, Iterator, List, Tuple
from unittest import mock

import pytest

from posthog import _feature_flags_v2 as v2
from posthog.client import Client
from posthog.request import GetResponse
from posthog.test.test_experiment_exposure import (
    EXPOSURE,
    FLAG_CALLED,
    _attribution,
    _record,
    _record_events,
    _response,
    _serving,
)
from posthog.test.test_feature_flags_v2_dispatch import (
    ABSENT,
    BOOLEAN,
    DISTINCT_ID,
    HOLDOUT,
    MISSING_CONTEXT,
    RULE,
    SPLIT_RULE,
    _definition,
    _experiment,
    _filters,
    _load,
    _load_from_cache,
    _no_remote_request,
    _person,
    _Provider,
    _rollout,
    _targeted,
    _v1_definition,
)
from posthog.test.test_utils import FAKE_TEST_API_KEY

KEY = "company-shelf"
GROUP_TYPES = {"0": "company", "1": "workspace"}
# Every hash of these tests puts this company on the other side than DISTINCT_ID: inside
# the rollout, in the second variant and outside the holdout.
COMPANY = "acme"
# On the same side as DISTINCT_ID.
OTHER_COMPANY = "harbor-press"


@pytest.fixture
def client() -> Iterator[Client]:
    client = Client(FAKE_TEST_API_KEY, send=False, secret_key="secret-key")
    yield client
    client.shutdown()


# --- Definitions -------------------------------------------------------------------


def _group(key: str, operator: str, value: Any) -> Dict[str, Any]:
    return {**_person(key, operator, value), "type": "group", "group_type_index": 0}


def _group_flag(
    *rules: Dict[str, Any],
    return_type: str = "string",
    default: Any = "standard",
    active: bool = True,
    has_experiment: bool = False,
    **filters: Any,
) -> Dict[str, Any]:
    # A rule of a group flag does not say what it assigns by.
    rules = tuple(
        {field: value for field, value in rule.items() if field != "assign_by"}
        for rule in rules
    )
    return _definition(
        KEY,
        {
            **_filters(*rules, return_type=return_type, default=default),
            "aggregation_group_type_index": 0,
            **filters,
        },
        active=active,
        flag_id=77,
        version=3,
        has_experiment=has_experiment,
    )


EVERYONE = _group_flag(_targeted("compact"))
NEEDS_PLAN = _group_flag(
    _targeted("compact", properties=(_group("plan", "exact", "pro"),))
)
SPLIT = _group_flag(
    _experiment(("alphabetical", 50, "by-title"), ("recent", 50, "by-date")),
    default="by-title",
    has_experiment=True,
)


# --- Reading a flag ------------------------------------------------------------------


def _reads(client: Client, **context: Any) -> Dict[str, Any]:
    """What each read of the flag gives, by read."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        result = client.get_feature_flag_result(KEY, DISTINCT_ID, **context)
        snapshot = client.evaluate_flags(DISTINCT_ID, **context)
        return {
            "result": result
            and (result.get_value(), result.enabled, result.variant, result.payload),
            "get_feature_flag": client.get_feature_flag(KEY, DISTINCT_ID, **context),
            "feature_enabled": client.feature_enabled(KEY, DISTINCT_ID, **context),
            "get_feature_flag_payload": client.get_feature_flag_payload(
                KEY, DISTINCT_ID, **context
            ),
            "get_all_flags": client.get_all_flags(DISTINCT_ID, **context),
            "get_all_flags_and_payloads": client.get_all_flags_and_payloads(
                DISTINCT_ID, **context
            ),
            "snapshot.get_flag": snapshot.get_flag(KEY),
            "snapshot.is_enabled": snapshot.is_enabled(KEY),
            "snapshot.get_flag_payload": snapshot.get_flag_payload(KEY),
            "snapshot.unresolved_flags": dict(snapshot.unresolved_flags),
        }


def _read_locally(client: Client, **context: Any) -> Tuple[Any, Any]:
    """The value and the reason code of a read that must make no request."""
    recording, events = _record_events(client)
    with _no_remote_request(), recording:
        result = client.get_feature_flag_result(KEY, DISTINCT_ID, **context)
    assert result is not None
    [called] = [event for event in events if event.name == FLAG_CALLED]
    assert called.properties["locally_evaluated"] is True
    return result.get_value(), called.properties["$feature_flag_reason_code"]


def _assert_falls_back(client: Client, reason: Any, **context: Any) -> Any:
    """The flag asks the flags service, and is unresolved without a request. Returns
    the arguments of the request."""
    remote = _response(_record("targeting_match", "from-remote", key=KEY))
    with _serving(remote) as served:
        result = client.get_feature_flag_result(KEY, DISTINCT_ID, **context)
    assert result is not None and result.get_value() == "from-remote"
    assert served.call_count == 1

    with _no_remote_request():
        local = client.get_feature_flag_result(
            KEY, DISTINCT_ID, only_evaluate_locally=True, **context
        )
        snapshot = client.evaluate_flags(
            DISTINCT_ID, only_evaluate_locally=True, **context
        )
    assert local is None
    assert snapshot.unresolved_flags == {KEY: reason}
    return served.call_args.kwargs


# --- The result a /flags?v=4 response gives --------------------------------------------

# Each flag, what the read passes, and the value and the record of the flags service.
RESULTS: Dict[str, Tuple[Dict[str, Any], Dict[str, Any], Any, Dict[str, Any]]] = {
    "targeting_match": (
        NEEDS_PLAN,
        {
            "groups": {"company": COMPANY},
            "group_properties": {"company": {"plan": "pro"}},
        },
        "compact",
        _record("targeting_match", "compact", rule_type="targeted_release"),
    ),
    "no_rule_match": (
        NEEDS_PLAN,
        {
            "groups": {"company": COMPANY},
            "group_properties": {"company": {"plan": "free"}},
        },
        "standard",
        _record("no_rule_match", "standard"),
    ),
    "rollout": (
        _group_flag(_rollout("compact", 50)),
        {"groups": {"company": COMPANY}},
        "compact",
        _record("targeting_match", "compact", rule_type="percentage_rollout"),
    ),
    "rollout_miss": (
        _group_flag(_rollout("compact", 50, on_rollout_miss="return_default")),
        {"groups": {"company": OTHER_COMPANY}},
        "standard",
        _record("rollout_miss", "standard", rule_type="percentage_rollout"),
    ),
    "experiment_split": (
        SPLIT,
        {"groups": {"company": COMPANY}},
        "by-date",
        _record(
            "experiment_split",
            "by-date",
            rule_type="experiment",
            rule_id=SPLIT_RULE,
            variant_key="recent",
            has_experiment=True,
        ),
    ),
    "holdout": (
        {**SPLIT, "filters": {**SPLIT["filters"], "holdout": HOLDOUT}},
        {"groups": {"company": OTHER_COMPANY}},
        "by-title",
        _record("holdout", "by-title", has_experiment=True),
    ),
    "number": (
        _group_flag(_targeted(24), return_type="number", default=12),
        {"groups": {"company": COMPANY}},
        True,
        _record("targeting_match", 24, rule_type="targeted_release"),
    ),
    # Null, not the flag default, so every getter reads the flag as off.
    "missing_group_key": (
        EVERYONE,
        {"groups": {"workspace": "north-library"}},
        False,
        _record("missing_group_key", None),
    ),
    "missing_group_key_of_an_object_flag": (
        _group_flag(
            _targeted({"palette": "sepia"}),
            return_type="object",
            default={"palette": "plain"},
        ),
        {},
        False,
        _record("missing_group_key", None),
    ),
}


def _what_the_events_say(events: List[Any]) -> List[Any]:
    # What only a remote read can say, or says about itself.
    left_out = {
        "locally_evaluated",
        "$feature_flag_request_id",
        "$feature_flag_evaluated_at",
    }
    return [
        (
            event.name,
            event.distinct_id,
            event.groups,
            {
                name: value
                for name, value in event.properties.items()
                if name not in left_out
            },
        )
        for event in events
    ]


@pytest.mark.parametrize("case", list(RESULTS))
def test_every_read_and_event_is_that_of_a_v4_response(client, case):
    definition, context, value, record = copy.deepcopy(RESULTS[case])
    record["key"] = KEY
    if "rule_type" in record["metadata"]:
        record["metadata"].setdefault("rule_id", RULE)
    _load(client, definition, group_type_mapping=GROUP_TYPES)
    remote_client = Client(FAKE_TEST_API_KEY, send=False)
    recording, local_events = _record_events(client)
    remote_recording, remote_events = _record_events(remote_client)

    try:
        with _no_remote_request(), recording:
            local = _reads(client, **context)
        with _serving(_response(record)), remote_recording:
            remote = _reads(remote_client, **context)
    finally:
        remote_client.shutdown()

    assert local["snapshot.get_flag"] == value
    assert local["snapshot.unresolved_flags"] == {}
    assert local == remote
    exposures = [EXPOSURE] if record["reason"]["code"] == "experiment_split" else []
    assert [event.name for event in local_events] == [FLAG_CALLED, *exposures]
    assert [event.properties["locally_evaluated"] for event in local_events] == [
        True for _ in local_events
    ]
    assert local_events[0].groups == context.get("groups", {})
    assert _what_the_events_say(local_events) == _what_the_events_say(remote_events)


def test_a_missing_group_key_names_no_rule(client):
    _load(client, SPLIT)
    recording, events = _record_events(client)

    with _no_remote_request(), recording:
        client.evaluate_flags(DISTINCT_ID).get_flag(KEY)

    [called] = events
    assert called.properties["$feature_flag_response"] is False
    assert _attribution(called.properties) == {
        "$feature_flag_config_version": 2,
        "$feature_flag_reason_code": "missing_group_key",
    }


# --- The group key --------------------------------------------------------------------


@pytest.mark.parametrize(
    "passed, key",
    [
        (COMPANY, COMPANY),
        # Nothing is trimmed.
        (" acme ", " acme "),
        (" ", " "),
        ("42.0", "42.0"),
        (42, "42"),
        (42.0, "42"),
        (0, "0"),
        (-0.0, "0"),
        (-7, "-7"),
        (2**53 - 1, "9007199254740991"),
    ],
    ids=repr,
)
def test_the_hash_and_a_filter_read_the_same_text_of_a_key(client, passed, key):
    targeting = {"properties": [_group("$group_key", "exact", key)]}
    _load(client, _group_flag({**_rollout("compact", 99.99), "targeting": targeting}))

    with mock.patch.object(v2, "_draw", return_value=0.0) as draw:
        value, reason = _read_locally(client, groups={"company": passed})

    assert (value, reason) == ("compact", "targeting_match")
    assert [call.args[2] for call in draw.call_args_list] == [key]


@pytest.mark.parametrize(
    "passed",
    [
        "",
        None,
        True,
        False,
        7.5,
        2**53,
        -(2**53),
        float(2**53),
        10**30,
        float("nan"),
        float("inf"),
        ["acme"],
        {"id": "acme"},
    ],
    ids=repr,
)
def test_any_other_value_is_no_key_and_that_is_final(client, passed):
    # A holdout of everyone and a rule for everyone are never reached.
    holdout = {**HOLDOUT, "exclusion_percentage": 100}
    _load(client, _group_flag(_targeted("compact"), holdout=holdout))

    assert _read_locally(client, groups={"company": passed}) == (
        False,
        "missing_group_key",
    )


@pytest.mark.parametrize(
    "groups, mapping",
    [
        (None, GROUP_TYPES),
        ({}, GROUP_TYPES),
        ({"workspace": COMPANY}, GROUP_TYPES),
        ({"company": COMPANY}, {"1": "company"}),
        # The project is known to have no group types.
        ({"company": COMPANY}, {}),
    ],
    ids=["none", "empty", "another_type", "another_index", "no_group_types"],
)
def test_no_read_without_the_flags_group_makes_a_request(client, groups, mapping):
    _load(client, _v1_definition("legacy-shelf"), EVERYONE, group_type_mapping=mapping)

    with _no_remote_request():
        reads = _reads(client, groups=groups)

    assert reads["get_all_flags"] == {"legacy-shelf": True, KEY: False}
    assert reads["snapshot.get_flag"] is False
    assert reads["snapshot.unresolved_flags"] == {}


@pytest.mark.parametrize(
    "passed",
    [uuid.UUID(int=31), Decimal("42"), datetime.date(2025, 6, 15), b"acme"],
    ids=lambda value: type(value).__name__,
)
def test_a_key_json_has_no_type_for_is_left_to_the_flags_service(client, passed):
    # The request sends a UUID as its text, which is a key.
    _load(client, EVERYONE)

    request = _assert_falls_back(client, MISSING_CONTEXT, groups={"company": passed})

    assert request["groups"] == {"company": passed}


def test_an_inactive_group_flag_needs_no_group(client):
    inactive = _group_flag(_targeted("compact"), active=False)
    for mapping in (GROUP_TYPES, ABSENT):
        _load(client, inactive, group_type_mapping=mapping)
        # A group of its own, so that the second read sends its event too.
        groups = {"workspace": str(mapping is ABSENT)}

        assert _read_locally(client, groups=groups) == (False, "flag_disabled")


# --- Definitions without a group type mapping --------------------------------------------


@pytest.mark.parametrize("mapping", [ABSENT, None], ids=["absent", "null"])
@pytest.mark.parametrize(
    "groups", [{"company": COMPANY}, {}], ids=["group", "no_group"]
)
def test_without_a_group_type_mapping_no_group_key_is_known(client, mapping, groups):
    legacy = _v1_definition("legacy-shelf")
    _load(client, legacy, BOOLEAN, EVERYONE, group_type_mapping=mapping)

    _assert_falls_back(client, MISSING_CONTEXT, groups=groups)
    with _no_remote_request():
        snapshot = client.evaluate_flags(
            DISTINCT_ID, groups=groups, only_evaluate_locally=True
        )
    # The other flags of the definitions are read as before.
    assert snapshot.get_flag("legacy-shelf") is True
    assert snapshot.get_flag("reading-mode") is True


def test_definitions_without_a_group_type_mapping_stay_so_in_the_cache():
    provider = _Provider()
    writer = Client(
        FAKE_TEST_API_KEY,
        send=False,
        secret_key="secret-key",
        flag_definition_cache_provider=provider,
    )
    response = GetResponse(data={"flags": [EVERYONE], "cohorts": {}})
    with mock.patch("posthog.client.get", return_value=response):
        writer._load_feature_flags()
    [stored] = provider.received
    reader = _load_from_cache(stored)

    try:
        for reading in (writer, reader):
            _assert_falls_back(reading, MISSING_CONTEXT, groups={"company": COMPANY})
    finally:
        writer.shutdown()
        reader.shutdown()


# --- The group's properties ---------------------------------------------------------------


@pytest.mark.parametrize(
    "context",
    [
        {},
        {"group_properties": {"company": {}}},
        {"group_properties": {"company": {"region": "north"}}},
        # The plan of something else than the flag's group.
        {"person_properties": {"plan": "pro"}},
        {"group_properties": {"workspace": {"plan": "pro"}}},
    ],
    ids=["none", "empty", "another_property", "person", "another_group_type"],
)
def test_a_group_property_that_was_not_passed_is_not_decided(client, context):
    _load(client, NEEDS_PLAN, group_type_mapping=GROUP_TYPES)
    groups = {"company": COMPANY, "workspace": "north-library"}

    _assert_falls_back(client, MISSING_CONTEXT, groups=groups, **context)


@pytest.mark.parametrize("operator", ["is_set", "is_not_set"])
def test_a_property_listed_as_absent_is_left_to_the_flags_service(client, operator):
    _load(
        client,
        _group_flag(
            _targeted("compact", properties=(_group("plan", operator, "pro"),))
        ),
    )
    listed = {"company": ["plan"]}

    request = _assert_falls_back(
        client,
        MISSING_CONTEXT,
        groups={"company": COMPANY},
        group_properties={"company": {"plan": "pro"}},
        group_property_keys_known_absent=listed,
    )

    assert request["group_property_keys_known_absent"] == listed


def test_the_group_key_is_known_even_when_it_is_listed_as_absent(client):
    is_company = _group("$group_key", "exact", COMPANY)
    _load(client, _group_flag(_targeted("compact", properties=(is_company,))))

    assert _read_locally(
        client,
        groups={"company": COMPANY},
        group_property_keys_known_absent={"company": ["$group_key"]},
    ) == ("compact", "targeting_match")


# --- Events -----------------------------------------------------------------------------


def test_each_group_of_a_person_sends_its_own_events(client):
    _load(client, SPLIT)
    recording, events = _record_events(client)

    with _no_remote_request(), recording:
        for company in (COMPANY, OTHER_COMPANY, COMPANY):
            groups = {"company": company}
            client.get_feature_flag_result(KEY, DISTINCT_ID, groups=groups)
            client.evaluate_flags(DISTINCT_ID, groups=groups).get_flag(KEY)

    assert [
        (event.name, event.groups, event.properties["$feature_flag_variant_key"])
        for event in events
    ] == [
        (FLAG_CALLED, {"company": COMPANY}, "recent"),
        (EXPOSURE, {"company": COMPANY}, "recent"),
        (FLAG_CALLED, {"company": OTHER_COMPANY}, "alphabetical"),
        (EXPOSURE, {"company": OTHER_COMPANY}, "alphabetical"),
    ]


def test_a_remote_read_for_the_same_group_sends_no_second_event(client):
    _, context, _, record = copy.deepcopy(RESULTS["experiment_split"])
    record["key"] = KEY
    recording, events = _record_events(client)

    with _serving(_response(record)) as served, recording:
        _load(client, SPLIT)
        client.get_feature_flag_result(KEY, DISTINCT_ID, **context)
        _load(client)
        client.get_feature_flag_result(KEY, DISTINCT_ID, **context)

    assert served.call_count == 1
    assert [event.name for event in events] == [FLAG_CALLED, EXPOSURE]


# --- Payload reads with a match value -------------------------------------------------------


@pytest.mark.parametrize("match_value", ["compact", False, True], ids=repr)
def test_a_match_value_payload_read_makes_no_request(client, match_value):
    # Only True on a number or object flag evaluates the flag, here to no value.
    _load(client, _group_flag(_targeted(24), return_type="number", default=12))

    with _no_remote_request(), warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        payload = client.get_feature_flag_payload(
            KEY, DISTINCT_ID, match_value=match_value
        )

    assert payload is None
