"""Version 1 local evaluation reads dates in the project's timezone when it is known.

The flags service reads a date without a UTC offset and a relative date in the
project's timezone, on both sides of a comparison. When the flag definitions give a
timezone that resolves here, local evaluation reads them the same way, and a wall clock
that the timezone skips makes the comparison inconclusive. Without a timezone, it reads
them in UTC, as before; the unchanged date tests in ``test_feature_flags.py`` cover
that case. Every flag, identity and property here is invented.
"""

import datetime
import sys
from typing import Any, Dict, Iterator, List
from zoneinfo import ZoneInfo

import pytest
from dateutil import tz as dateutil_tz
from freezegun import freeze_time

from posthog.client import Client
from posthog.feature_flags import InconclusiveMatchError, match_property
from posthog.test.test_feature_flags_v2_dispatch import (
    ABSENT,
    UNKNOWN_TIMEZONES,
    _no_remote_request,
)
from posthog.test.test_utils import FAKE_TEST_API_KEY
from posthog.types import UnresolvedFlagReason

OSLO = ZoneInfo("Europe/Oslo")
# Relative dates count back from 14:00 in Oslo, after the clocks went forward at 01:00
# UTC that day.
NOW = "2024-03-31T12:00:00Z"


def _date_filter(operator: str, value: Any) -> Dict[str, Any]:
    return {"key": "joined_at", "operator": operator, "value": value, "type": "person"}


MISSING_CONTEXT = UnresolvedFlagReason.MISSING_CONTEXT
UNSUPPORTED = UnresolvedFlagReason.UNSUPPORTED_DEFINITION

# Each row: the filter's operator and value, the person's value, and whether they
# match in Europe/Oslo and with an unknown timezone, which reads them in UTC. A reason
# means inconclusive with that reason.
ROWS = {
    # In Oslo, 2024-03-31 starts at 23:00 UTC the day before.
    "date_filter": (
        "is_date_before",
        "2024-03-31",
        "2024-03-30T23:30:00Z",
        False,
        True,
    ),
    "date_filter_after": (
        "is_date_after",
        "2024-03-31",
        "2024-03-30T23:30:00Z",
        True,
        False,
    ),
    # 10:00 in Oslo that day is 08:00 UTC.
    "date_and_time_filter": (
        "is_date_after",
        "2024-03-31 10:00:00",
        "2024-03-31T09:00:00Z",
        True,
        False,
    ),
    "date_and_time_filter_to_the_minute": (
        "is_date_after",
        "2024-03-31T10:00",
        "2024-03-31T09:00:00Z",
        True,
        False,
    ),
    "date_and_time_filter_with_fraction": (
        "is_date_after",
        "2024-03-31 10:00:00.500",
        "2024-03-31T09:00:00Z",
        True,
        False,
    ),
    "filter_with_offset": (
        "is_date_after",
        "2024-03-31T10:00:00+02:00",
        "2024-03-31T09:00:00Z",
        True,
        True,
    ),
    "property_without_offset": (
        "is_date_before",
        "2024-03-31T00:00:00Z",
        "2024-03-31 00:30:00",
        True,
        False,
    ),
    # A remote evaluation sends a date as "2024-03-31", which the flags service reads
    # as midnight in Oslo: 23:00 UTC the day before.
    "property_date": (
        "is_date_before",
        "2024-03-30T23:30:00Z",
        datetime.date(2024, 3, 31),
        True,
        False,
    ),
    # And a datetime without a timezone as "2024-03-31T00:30:00", a wall clock there.
    "property_datetime_without_timezone": (
        "is_date_before",
        "2024-03-31T00:00:00Z",
        datetime.datetime(2024, 3, 31, 0, 30),
        True,
        False,
    ),
    "property_datetime_with_timezone": (
        "is_date_before",
        "2024-03-31T00:00:00Z",
        datetime.datetime(2024, 3, 31, 0, 30, tzinfo=OSLO),
        True,
        True,
    ),
    # 02:30 on 2024-10-27 happens twice in Oslo, at 00:30 and 01:30 UTC. The earlier
    # instant counts.
    "repeated_wall_clock": (
        "is_date_after",
        "2024-10-27 02:30:00",
        "2024-10-27T01:00:00Z",
        True,
        False,
    ),
    # Compared as instants, also with a datetime in Oslo: this one is the later 02:30.
    "repeated_wall_clock_against_the_same_zone": (
        "is_date_before",
        "2024-10-27 02:45:00",
        datetime.datetime(2024, 10, 27, 2, 30, tzinfo=OSLO, fold=1),
        False,
        True,
    ),
    # 02:30 on 2024-03-31 never happens in Oslo, so it has no instant there.
    "skipped_wall_clock": (
        "is_date_before",
        "2024-03-31 02:30:00",
        "2024-03-31T00:00:00Z",
        UNSUPPORTED,
        True,
    ),
    "property_in_skipped_wall_clock": (
        "is_date_before",
        "2024-04-01",
        "2024-03-31 02:30:00",
        MISSING_CONTEXT,
        True,
    ),
    "property_datetime_in_skipped_wall_clock": (
        "is_date_before",
        "2024-04-01",
        datetime.datetime(2024, 3, 31, 2, 30),
        MISSING_CONTEXT,
        True,
    ),
    # Another form without an offset that Python reads is a wall clock there too.
    "other_form": (
        "is_date_before",
        "2024-03-31_10:00",
        "2024-03-31T09:30:00Z",
        False,
        True,
    ),
    # One day back from 14:00 in Oslo is 14:00 there the day before, before the clocks
    # went forward: 13:00 UTC, not 12:00.
    "relative_days": ("is_date_after", "-1d", "2024-03-30T12:30:00Z", False, True),
    # Hours count back on the wall clock too: 01:00 in Oslo, which is 00:00 UTC.
    "relative_hours": ("is_date_before", "-13h", "2024-03-30T23:30:00Z", True, False),
    # Twelve hours back is 02:00 in Oslo, which the clocks skipped that night.
    "relative_hours_into_skipped_wall_clock": (
        "is_date_before",
        "-12h",
        "2024-03-30T23:30:00Z",
        UNSUPPORTED,
        True,
    ),
    "relative_months": ("is_date_after", "-1m", "2024-02-29T12:30:00Z", False, True),
    # What local evaluation cannot read is inconclusive as before.
    "invalid_filter": (
        "is_date_before",
        "not-a-date",
        "2024-03-30T23:30:00Z",
        UNSUPPORTED,
        UNSUPPORTED,
    ),
    "relative_filter_out_of_range": (
        "is_date_before",
        "-10000d",
        "2024-03-30T23:30:00Z",
        UNSUPPORTED,
        UNSUPPORTED,
    ),
    "invalid_property": (
        "is_date_before",
        "2024-03-31",
        "not-a-date",
        MISSING_CONTEXT,
        MISSING_CONTEXT,
    ),
    "property_number": (
        "is_date_before",
        "2024-03-31",
        1711839600,
        MISSING_CONTEXT,
        MISSING_CONTEXT,
    ),
    # The flags service reads a number in a string as Unix seconds. Without a timezone
    # it is read as before: as a date from Python 3.11, whose parser takes "20240601".
    "property_number_text": (
        "is_date_before",
        "2024-03-31",
        "20240601",
        MISSING_CONTEXT,
        False if sys.version_info >= (3, 11) else MISSING_CONTEXT,
    ),
}


def _match(prop: Dict[str, Any], value: Any, timezone: Any) -> Any:
    """Whether the filter matches, or the reason it is inconclusive."""
    try:
        return match_property(prop, {"joined_at": value}, timezone=timezone)
    except InconclusiveMatchError as error:
        return error.reason


@freeze_time(NOW)
@pytest.mark.parametrize(
    "operator, value, joined_at, in_oslo, in_utc", list(ROWS.values()), ids=list(ROWS)
)
# dateutil's tzinfo gives a wall clock in a gap one offset for either fold.
@pytest.mark.parametrize(
    "oslo", [OSLO, dateutil_tz.gettz("Europe/Oslo")], ids=["zoneinfo", "dateutil"]
)
def test_a_date_is_read_in_the_project_timezone_when_it_is_known(
    operator, value, joined_at, in_oslo, in_utc, oslo
):
    prop = _date_filter(operator, value)

    assert _match(prop, joined_at, oslo) is in_oslo
    assert _match(prop, joined_at, None) is in_utc


LOS_ANGELES = ZoneInfo("America/Los_Angeles")


@pytest.mark.parametrize(
    "now, operator, value, joined_at, expected",
    [
        # Midnight on 2024-06-01 in Los Angeles is 07:00 UTC.
        (
            "2024-06-15T00:00:00Z",
            "is_date_after",
            "2024-06-01",
            "2024-06-01T03:00:00Z",
            False,
        ),
        # One hour back from 02:30 PST on 2024-11-03 is 01:30, which happens twice
        # that night: first at 08:30 UTC, then at 09:30. The first counts.
        ("2024-11-03T10:30:00Z", "is_date_after", "1h", "2024-11-03T08:45:00Z", True),
        ("2024-11-03T10:30:00Z", "is_date_before", "1h", "2024-11-03T09:00:00Z", False),
        # One hour back from 03:30 PDT on 2024-03-10 is 02:30, which never happens.
        (
            "2024-03-10T10:30:00Z",
            "is_date_after",
            "1h",
            "2024-03-10T09:30:00Z",
            UNSUPPORTED,
        ),
    ],
    ids=["naive_date", "overlap_after", "overlap_before", "gap"],
)
def test_the_date_scenarios_of_the_local_evaluation_spec(
    now, operator, value, joined_at, expected
):
    with freeze_time(now):
        result = _match(_date_filter(operator, value), joined_at, LOS_ANGELES)

    assert result is expected


# The filter of a skipped wall clock is unusable whatever the call passes, so it
# outranks a property the call left out.
SKIPPED_FILTER = _date_filter("is_date_before", "2024-03-31 02:30:00")


@pytest.mark.parametrize(
    "timezone, reason", [(OSLO, UNSUPPORTED), (None, MISSING_CONTEXT)], ids=str
)
def test_a_skipped_wall_clock_filter_outranks_an_omitted_property(timezone, reason):
    with pytest.raises(InconclusiveMatchError) as error:
        match_property(SKIPPED_FILTER, {}, timezone=timezone)

    assert error.value.reason == reason


# --- Through the client --------------------------------------------------------------

# Before midnight in Oslo, after it in UTC.
JOINED_AT = "2024-03-30T23:30:00Z"
DATE_FILTER = _date_filter("is_date_before", "2024-03-31")


def _flag(key: str, *properties: Dict[str, Any], **filters: Any) -> Dict[str, Any]:
    return {
        "id": 3,
        "key": key,
        "active": True,
        "filters": {
            "groups": [{"properties": list(properties), "rollout_percentage": 100}],
            **filters,
        },
    }


FLAGS: List[Dict[str, Any]] = [
    _flag("early-reader", DATE_FILTER),
    _flag("early-cohort", {"key": "id", "type": "cohort", "value": 7}),
    _flag(
        "early-company",
        {**DATE_FILTER, "type": "group", "group_type_index": 0},
        aggregation_group_type_index=0,
    ),
    _flag(
        "early-dependent",
        {
            "key": "early-reader",
            "type": "flag",
            "operator": "flag_evaluates_to",
            "value": True,
            "dependency_chain": ["early-reader"],
        },
    ),
]
COHORTS = {"7": {"type": "OR", "values": [{"type": "AND", "values": [DATE_FILTER]}]}}


@pytest.fixture
def client() -> Iterator[Client]:
    client = Client(FAKE_TEST_API_KEY, send=False, secret_key="secret-key")
    yield client
    client.shutdown()


def _load(client: Client, timezone: Any, flags: List[Dict[str, Any]] = FLAGS) -> None:
    data: Dict[str, Any] = {
        "flags": flags,
        "group_type_mapping": {"0": "company"},
        "cohorts": COHORTS,
    }
    if timezone is not ABSENT:
        data["timezone"] = timezone
    client._update_flag_state(data)


def _local_values(client: Client) -> Dict[str, Any]:
    with _no_remote_request():
        snapshot = client.evaluate_flags(
            "reader-7",
            person_properties={"joined_at": JOINED_AT},
            groups={"company": "inkwell"},
            group_properties={"company": {"joined_at": JOINED_AT}},
            only_evaluate_locally=True,
        )
    assert snapshot.unresolved_flags == {}
    return {key: snapshot.get_flag(key) for key in snapshot.keys}


def test_every_kind_of_filter_reads_dates_in_the_project_timezone(client):
    _load(client, "Europe/Oslo")

    assert _local_values(client) == {flag["key"]: False for flag in FLAGS}


@pytest.mark.parametrize(
    "timezone", list(UNKNOWN_TIMEZONES.values()), ids=list(UNKNOWN_TIMEZONES)
)
def test_without_a_known_timezone_dates_are_read_in_utc_as_before(client, timezone):
    _load(client, timezone)

    assert _local_values(client) == {flag["key"]: True for flag in FLAGS}


# Without the group key, the person conditions of a group flag still run.
EARLY_MEMBER = {
    "id": 3,
    "key": "early-member",
    "active": True,
    "filters": {
        "aggregation_group_type_index": 0,
        "groups": [
            {
                "properties": [DATE_FILTER],
                "rollout_percentage": 100,
                "aggregation_group_type_index": None,
            }
        ],
    },
}


@pytest.mark.parametrize(
    "timezone, joined_early",
    [("Europe/Oslo", False), (ABSENT, True)],
    ids=["oslo", "unknown"],
)
def test_a_person_condition_of_a_group_flag_without_a_group_key_reads_the_timezone(
    client, timezone, joined_early
):
    _load(client, timezone, [EARLY_MEMBER])

    with _no_remote_request():
        snapshot = client.evaluate_flags(
            "reader-7",
            person_properties={"joined_at": JOINED_AT},
            only_evaluate_locally=True,
        )

    assert snapshot.unresolved_flags == {}
    assert snapshot.get_flag("early-member") is joined_early


@pytest.mark.parametrize(
    "timezone, reason",
    [("Europe/Oslo", UNSUPPORTED), (ABSENT, MISSING_CONTEXT)],
    ids=["oslo", "unknown"],
)
def test_a_flag_on_a_skipped_wall_clock_is_unresolved_without_the_property(
    client, timezone, reason
):
    _load(client, timezone, [_flag("skipped-gate", SKIPPED_FILTER)])

    with _no_remote_request():
        snapshot = client.evaluate_flags("reader-7", only_evaluate_locally=True)

    assert snapshot.unresolved_flags == {"skipped-gate": reason}
