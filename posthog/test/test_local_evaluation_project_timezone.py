"""Version 1 local evaluation reads dates in the project's timezone when it is known.

The flags service reads a date without a UTC offset and a relative date in the
project's timezone, on both sides of a comparison. When the flag definitions give a
timezone that resolves here, local evaluation reads them the same way. Without one, it
reads them in UTC, as before; the unchanged date tests in ``test_feature_flags.py``
cover that case. Every flag, identity and property here is invented.
"""

import datetime
from typing import Any, Dict, Iterator, List
from unittest import mock
from zoneinfo import ZoneInfo

import pytest
from freezegun import freeze_time

from posthog.client import Client
from posthog.feature_flags import InconclusiveMatchError, match_property
from posthog.test.test_utils import FAKE_TEST_API_KEY
from posthog.types import UnresolvedFlagReason

OSLO = ZoneInfo("Europe/Oslo")
# Relative dates count back from 14:00 in Oslo, after the clocks went forward at 01:00
# UTC that day.
NOW = "2024-03-31T12:00:00Z"


def _date_filter(operator: str, value: Any) -> Dict[str, Any]:
    return {"key": "joined_at", "operator": operator, "value": value, "type": "person"}


# Each row: the filter's operator and value, the person's value, and whether they
# match in Europe/Oslo and with an unknown timezone, which reads them in UTC.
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
    # 02:30 on 2024-03-31 never happens in Oslo, so it matches nothing.
    "skipped_wall_clock_before": (
        "is_date_before",
        "2024-03-31 02:30:00",
        "2024-03-31T00:00:00Z",
        False,
        True,
    ),
    "skipped_wall_clock_after": (
        "is_date_after",
        "2024-03-31 02:30:00",
        "2024-03-31T03:00:00Z",
        False,
        True,
    ),
    "property_in_skipped_wall_clock": (
        "is_date_before",
        "2024-04-01",
        "2024-03-31 02:30:00",
        False,
        True,
    ),
    # The flags service reads other forms without an offset in UTC, so they stay so.
    "other_form": (
        "is_date_before",
        "2024-03-31_10:00",
        "2024-03-31T09:30:00Z",
        True,
        True,
    ),
    # One day back from 14:00 in Oslo is 14:00 there the day before, before the clocks
    # went forward: 13:00 UTC, not 12:00.
    "relative_days": ("is_date_after", "-1d", "2024-03-30T12:30:00Z", False, True),
    # Hours count back on the wall clock too: 01:00 in Oslo, which is 00:00 UTC.
    "relative_hours": ("is_date_before", "-13h", "2024-03-30T23:30:00Z", True, False),
    "relative_months": ("is_date_after", "-1m", "2024-02-29T12:30:00Z", False, True),
}


@freeze_time(NOW)
@pytest.mark.parametrize(
    "operator, value, joined_at, in_oslo, in_utc", list(ROWS.values()), ids=list(ROWS)
)
def test_a_date_is_read_as_the_flags_service_reads_it(
    operator, value, joined_at, in_oslo, in_utc
):
    prop = _date_filter(operator, value)
    properties = {"joined_at": joined_at}

    assert match_property(prop, properties, timezone=OSLO) is in_oslo
    assert match_property(prop, properties) is in_utc


@pytest.mark.parametrize(
    "value, joined_at, reason",
    [
        (
            "not-a-date",
            "2024-03-30T23:30:00Z",
            UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        ),
        (
            "-10000d",
            "2024-03-30T23:30:00Z",
            UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        ),
        ("2024-03-31", "not-a-date", UnresolvedFlagReason.MISSING_CONTEXT),
        ("2024-03-31", 1711839600, UnresolvedFlagReason.MISSING_CONTEXT),
    ],
    ids=["filter", "relative_filter_out_of_range", "property", "property_number"],
)
def test_a_date_local_evaluation_cannot_read_is_inconclusive_as_before(
    value, joined_at, reason
):
    prop = _date_filter("is_date_before", value)

    for timezone in (OSLO, None):
        with pytest.raises(InconclusiveMatchError) as error:
            match_property(prop, {"joined_at": joined_at}, timezone=timezone)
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

# A field the definitions response leaves out.
ABSENT: Any = object()


@pytest.fixture
def client() -> Iterator[Client]:
    client = Client(FAKE_TEST_API_KEY, send=False, secret_key="secret-key")
    yield client
    client.shutdown()


def _load(client: Client, timezone: Any) -> None:
    data: Dict[str, Any] = {
        "flags": FLAGS,
        "group_type_mapping": {"0": "company"},
        "cohorts": COHORTS,
    }
    if timezone is not ABSENT:
        data["timezone"] = timezone
    client._update_flag_state(data)


def _local_values(client: Client) -> Dict[str, Any]:
    with mock.patch("posthog.client.flags", side_effect=AssertionError("/flags")):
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
    "timezone",
    [ABSENT, None, "", "Europe/Atlantis"],
    ids=["absent", "null", "empty", "unresolvable"],
)
def test_without_a_known_timezone_dates_are_read_in_utc_as_before(client, timezone):
    _load(client, timezone)

    assert _local_values(client) == {flag["key"]: True for flag in FLAGS}
