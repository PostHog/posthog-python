"""Person and group filters read the properties the flags service routes them to,
whatever the condition aggregates on (sdk-specs local-feature-flag-evaluator,
per-condition aggregation)."""

import unittest
from unittest import mock
from uuid import UUID

from parameterized import parameterized

from posthog.client import Client
from posthog.feature_flags import _get_definition_unresolved_reason
from posthog.test.test_utils import FAKE_TEST_API_KEY
from posthog.types import UnresolvedFlagReason

ORGANIZATION = 0
PROJECT = 1
UNMAPPED = 9
UUID_GROUP_KEY = UUID("0190e6a4-0000-7000-8000-0000000000c9")


def _filter(filter_type, operator, value=None, key="tier", **extra):
    prop = {"key": key, "type": filter_type, "operator": operator, **extra}
    if value is not None:
        prop["value"] = value
    return prop


def _flag(prop, aggregation=ORGANIZATION):
    return {
        "id": 1,
        "key": "flag",
        "active": True,
        "filters": {
            "aggregation_group_type_index": aggregation,
            "groups": [{"properties": [prop], "rollout_percentage": 100}],
        },
    }


class TestFilterRouting(unittest.TestCase):
    def setUp(self):
        self.client = Client(FAKE_TEST_API_KEY, send=False)
        self.client.group_type_mapping = {"0": "organization", "1": "project"}
        flags_patch = mock.patch("posthog.client.flags")
        self.flags = flags_patch.start()
        self.addCleanup(flags_patch.stop)
        self.addCleanup(self.client.shutdown)

    def evaluate(self, flag, **kwargs):
        self.client.feature_flags = [flag]
        snapshot = self.client.evaluate_flags(
            "user-1", only_evaluate_locally=True, **kwargs
        )
        self.flags.assert_not_called()
        return snapshot

    def assert_local(self, flag, expected, **kwargs):
        snapshot = self.evaluate(flag, **kwargs)
        self.assertEqual(dict(snapshot.unresolved_flags), {})
        self.assertIs(snapshot.get_flag("flag"), expected)

    def assert_unresolved(self, flag, reason, **kwargs):
        snapshot = self.evaluate(flag, **kwargs)
        self.assertEqual(dict(snapshot.unresolved_flags), {"flag": reason})

    def test_person_filter_in_a_group_condition_reads_person_properties(self):
        self.assert_local(
            _flag(_filter("person", "exact", "pro", key="plan")),
            True,
            groups={"organization": "acme"},
            person_properties={"plan": "pro"},
            group_properties={"organization": {"plan": "free"}},
        )

    def test_person_filter_in_a_group_condition_reads_the_person_listing(self):
        self.assert_local(
            _flag(_filter("person", "is_not_set", key="plan")),
            True,
            groups={"organization": "acme"},
            group_properties={"organization": {"plan": "free"}},
            person_property_keys_known_absent=["plan"],
        )

    @parameterized.expand(
        [
            ("supplied", {"person_properties": {"tier": "enterprise"}}),
            (
                "listed",
                {
                    "person_property_keys_known_absent": ["tier"],
                    "group_property_keys_known_absent": {"organization": ["tier"]},
                },
            ),
        ]
    )
    def test_index_less_group_filter_in_a_person_condition_is_unsupported(
        self, _name, kwargs
    ):
        self.assert_unresolved(
            _flag(_filter("group", "is_not_set"), aggregation=None),
            UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
            groups={"organization": "acme"},
            group_properties={"organization": {"tier": "enterprise"}},
            **kwargs,
        )

    @parameterized.expand(
        [
            (
                "listed",
                "is_not_set",
                None,
                {
                    "groups": {"organization": "acme", "project": "web"},
                    "group_property_keys_known_absent": {"project": ["tier"]},
                },
                True,
            ),
            (
                "supplied",
                "exact",
                "pro",
                {
                    "groups": {"organization": "acme", "project": "web"},
                    "group_properties": {"project": {"tier": "pro"}},
                },
                True,
            ),
            ("no_key_is_not_set", "is_not_set", None, {}, True),
            ("no_key_exact", "exact", "enterprise", {}, False),
            (
                "no_key_supplied",
                "exact",
                "pro",
                {"group_properties": {"project": {"tier": "pro"}}},
                True,
            ),
        ]
    )
    def test_group_filter_of_another_group_type_reads_that_group_type(
        self, _name, operator, value, project_context, expected
    ):
        groups = project_context.pop("groups", {"organization": "acme"})
        group_properties = {
            "organization": {"tier": "enterprise"},
            **project_context.pop("group_properties", {}),
        }
        self.assert_local(
            _flag(_filter("group", operator, value, group_type_index=PROJECT)),
            expected,
            groups=groups,
            group_properties=group_properties,
            **project_context,
        )

    @parameterized.expand([("text", "web"), ("uuid", UUID_GROUP_KEY)])
    def test_group_filter_of_another_group_type_with_a_key_and_no_properties(
        self, _name, group_key
    ):
        self.assert_unresolved(
            _flag(_filter("group", "is_not_set", group_type_index=PROJECT)),
            UnresolvedFlagReason.MISSING_CONTEXT,
            groups={"organization": "acme", "project": group_key},
            group_properties={"organization": {"tier": "enterprise"}},
        )

    @parameterized.expand(
        [
            (
                "group_key",
                "is_not_set",
                None,
                {"groups": {"organization": "acme"}},
                False,
            ),
            (
                "uuid_group_key",
                "is_not_set",
                None,
                {"groups": {"organization": UUID_GROUP_KEY}},
                False,
            ),
            ("no_context_is_not_set", "is_not_set", None, {}, True),
            ("no_context_exact", "exact", "enterprise", {}, False),
            (
                "group_property_without_key",
                "is_not_set",
                None,
                {"group_properties": {"organization": {"tier": "enterprise"}}},
                False,
            ),
            (
                "empty_group_key",
                "is_not_set",
                None,
                {"groups": {"organization": ""}},
                True,
            ),
        ]
    )
    def test_group_filter_with_an_unmapped_group_type_index(
        self, _name, operator, value, context, expected
    ):
        self.assert_local(
            _flag(
                _filter("group", operator, value, group_type_index=UNMAPPED),
                aggregation=None,
            ),
            expected,
            **context,
        )

    def test_index_less_group_filter_in_a_person_condition_is_known_at_load(self):
        self.assertEqual(
            _get_definition_unresolved_reason(
                _flag(_filter("group", "is_not_set"), aggregation=None),
                {},
                {},
                {"0": "organization"},
            ),
            UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
        )
        self.assertIsNone(
            _get_definition_unresolved_reason(
                _flag(_filter("group", "is_not_set")), {}, {}, {"0": "organization"}
            )
        )

    def test_person_cohort_leaf_in_a_group_condition_reads_person_properties(self):
        self.client.cohorts = {
            "5": {
                "type": "AND",
                "values": [
                    _filter("person", "exact", "pro", key="plan"),
                    _filter("group", "exact", "enterprise", group_type_index=0),
                ],
            }
        }
        self.assert_local(
            _flag({"key": "id", "value": 5, "type": "cohort"}),
            True,
            groups={"organization": "acme"},
            person_properties={"plan": "pro"},
            group_properties={"organization": {"plan": "free", "tier": "enterprise"}},
        )

    def test_person_cohort_leaf_in_a_group_condition_reads_the_person_listing(self):
        self.client.cohorts = {
            "5": {
                "type": "AND",
                "values": [_filter("person", "is_not_set", key="plan")],
            }
        }
        self.assert_local(
            _flag({"key": "id", "value": 5, "type": "cohort"}),
            True,
            groups={"organization": "acme"},
            group_properties={"organization": {"plan": "free"}},
            person_property_keys_known_absent=["plan"],
        )

    def test_null_group_properties_are_not_sent_to_flags(self):
        self.flags.return_value = {"flags": {}}
        self.client.evaluate_flags(
            "user-1",
            group_properties={"organization": None, "project": {"tier": "pro"}},
        )
        self.assertEqual(
            self.flags.call_args.kwargs["group_properties"],
            {"project": {"tier": "pro"}},
        )
