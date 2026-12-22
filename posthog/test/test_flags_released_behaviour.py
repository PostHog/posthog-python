"""Legacy flag results pinned to the results posthog 7.82.1 recorded.

``fixtures/released_flags_7_82_1.json`` was recorded with posthog 7.82.1 from the
``v2`` response shape; ``released_flags_scenarios.py`` describes the scenarios and how
to regenerate the file. Each scenario runs here from the ``v2`` shape and from the
``v4`` shape of the same flags, so a change shared by both readers is caught too.
Where the expected result differs from 7.82.1, the test says which decision makes
it differ.
"""

import copy
import json
from pathlib import Path
from typing import Any, Dict

import pytest

from posthog.test import released_flags_scenarios as scenarios

RELEASED = json.loads(
    (Path(__file__).with_name("fixtures") / "released_flags_7_82_1.json").read_text(
        encoding="utf-8"
    )
)["results"]
SHAPES = ["v2", "v4"]
# Events no longer carry the properties PostHog does not store, which 7.82.1 sent.
DROPPED_EVENT_PROPERTIES = ("$active_feature_flags", "$feature_flag_payload")


def _released(*path: str) -> Any:
    """A copy of a 7.82.1 result, without the event properties no longer sent."""
    expected = RELEASED
    for key in path:
        expected = expected[key]
    expected = copy.deepcopy(expected)
    for _, properties in expected["events"]:
        for key in DROPPED_EVENT_PROPERTIES:
            properties.pop(key, None)
    return expected


@pytest.fixture(scope="module", params=SHAPES)
def results(request: Any) -> Dict[str, Any]:
    return scenarios.run_all(request.param)


def test_every_legacy_getter_and_event_matches_7_82_1(request, results):
    expected = _released("getters")
    # A record without a flag ID or version reads them as absent (None), where 7.82.1
    # read 0. Events already left out both, so only the parsed record differs.
    sparse = expected["get_flags_decision"]["flags"]["sparse"]["metadata"]
    assert (sparse["id"], sparse["version"]) == (0, 0)
    sparse["id"] = sparse["version"] = None

    # An explicit failed record has no evaluated value or payload. 7.82.1 treated
    # it as disabled, included it in bulk results, and returned its payload.
    failed = expected["get_flags_decision"]["flags"]["server-failed"]["metadata"]
    assert failed["payload"] == '{"columns": 2}'
    failed["payload"] = None
    for read in ["get_feature_flag_payload", "snapshot.get_flag_payload"]:
        assert expected[f"{read}:server-failed"] == {"columns": 2}
        expected[f"{read}:server-failed"] = None
    assert expected["get_feature_flag_result:server-failed"][2] == {"columns": 2}
    expected["get_feature_flag_result:server-failed"] = None
    for read in ["get_feature_flag", "feature_enabled", "snapshot.get_flag"]:
        assert expected[f"{read}:server-failed"] is False
        expected[f"{read}:server-failed"] = None
    for read in ["get_feature_variants", "get_all_flags"]:
        assert expected[read].pop("server-failed") is False
    for read in ["get_feature_flags_and_payloads", "get_all_flags_and_payloads"]:
        assert expected[read]["featureFlags"].pop("server-failed") is False
    expected["snapshot.keys"].remove("server-failed")
    failed_events = [
        properties
        for _, properties in expected["events"]
        if properties.get("$feature_flag") == "server-failed"
    ]
    assert failed_events
    for properties in failed_events:
        assert properties["$feature_flag_response"] is False
        properties["$feature_flag_response"] = None
        properties["$feature/server-failed"] = None
        properties["$feature_flag_error"] = "evaluation_failed"
    for name, properties in expected["events"]:
        if name in ["snapshot-event", "fetched-event"]:
            assert properties.pop("$feature/server-failed") is False

    if request.node.callspec.params["results"] == "v4":
        # A $feature_flag_called for a config version 2 record carries its config
        # version and reason code in place of the reason text. Only the v4 shape says
        # a record is config version 2; config version 1 events are unchanged.
        for name, properties in expected["events"]:
            if name == "$feature_flag_called" and properties[
                "$feature_flag"
            ].startswith("v2-"):
                assert (
                    properties.pop("$feature_flag_reason")
                    == scenarios.MATCHED["description"]
                )
                properties["$feature_flag_config_version"] = 2
                properties["$feature_flag_reason_code"] = scenarios.MATCHED["code"]

    assert results["getters"] == expected


def test_an_unreadable_record_fails_only_itself(results):
    # 7.82.1 failed the whole response when one record had a field of the wrong
    # type. That record now fails alone and reads as a disabled flag without reason
    # or metadata, and its siblings read as before.
    assert RELEASED["getters with an unreadable record"]["get_all_flags"] == {}

    as_disabled = _released("getters with the unreadable record read as disabled")
    assert results["getters with the unreadable record read as disabled"] == as_disabled

    # A single-flag read of the unreadable record still reports what 7.82.1
    # reported when the whole response failed: an unknown_error and no request
    # details. Only its value differs, disabled instead of None.
    expected = copy.deepcopy(as_disabled)
    released_events = RELEASED["getters with an unreadable record"]["events"]
    for event, released in zip(expected["events"], released_events):
        if (
            released[1].get("$feature_flag") == "unreadable"
            and released[1].get("$feature_flag_error") == "unknown_error"
        ):
            event[1].pop("$feature_flag_request_id")
            event[1].pop("$feature_flag_evaluated_at")
            event[1]["$feature_flag_error"] = "unknown_error"
    assert results["getters with an unreadable record"] == expected


@pytest.mark.parametrize("name", sorted(RELEASED["cache histories"]))
def test_fallback_cache_histories_match_7_82_1(results, name):
    # An unreadable record now fails only itself, but a single-flag read of it
    # still reports what 7.82.1 reported when the whole response failed: an
    # unknown_error, no request details, and the cached value.
    expected = _released("cache histories", name)
    if name == "good, server failed, timeout":
        # Explicit failure supplies no result and cannot poison the last good
        # cache entry. The later timeout still returns that successful pair.
        expected["results"][1] = None
        expected["results"][2] = copy.deepcopy(expected["results"][0])
        failed = expected["events"][1][1]
        failed["$feature_flag_response"] = None
        failed["$feature/cached"] = None
        failed["$feature_flag_error"] = "evaluation_failed"
        timeout = expected["events"][2][1]
        timeout["$feature_flag_response"] = "blue"
        timeout["$feature/cached"] = "blue"
    assert results["cache histories"][name] == expected
