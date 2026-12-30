import json
import logging
import unittest
import warnings
from unittest import mock

from parameterized import parameterized

from posthog.client import Client
from posthog.feature_flag_evaluations import FeatureFlagEvaluations
from posthog.request import GetResponse
from posthog.test.test_utils import FAKE_TEST_API_KEY
from posthog.types import UnresolvedFlagReason


def _flags_response_fixture():
    return {
        "flags": {
            "variant-flag": {
                "key": "variant-flag",
                "enabled": True,
                "variant": "variant-value",
                "reason": {"code": "variant", "description": "Matched condition set 3"},
                "metadata": {"id": 2, "version": 23, "payload": '{"key": "value"}'},
            },
            "boolean-flag": {
                "key": "boolean-flag",
                "enabled": True,
                "variant": None,
                "reason": {"code": "boolean", "description": "Matched condition set 1"},
                "metadata": {"id": 1, "version": 12},
            },
            "disabled-flag": {
                "key": "disabled-flag",
                "enabled": False,
                "variant": None,
                "reason": {
                    "code": "boolean",
                    "description": "Did not match any condition",
                },
                "metadata": {"id": 3, "version": 2},
            },
        },
        "requestId": "request-id-1",
        "evaluatedAt": 1640995200000,
    }


class TestEvaluateFlagsRemote(unittest.TestCase):
    def setUp(self):
        self.client = Client(FAKE_TEST_API_KEY)

    def tearDown(self):
        self.client.shutdown()

    @mock.patch("posthog.client.flags")
    def test_returns_a_FeatureFlagEvaluations_instance(self, patch_flags):
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")
        self.assertIsInstance(flags, FeatureFlagEvaluations)
        self.assertEqual(patch_flags.call_count, 1)

    def test_empty_flag_keys_returns_empty_without_evaluation_work(self):
        self.client.flag_cache = mock.Mock()

        with (
            mock.patch.object(
                self.client, "_add_local_person_and_group_properties"
            ) as add_local_properties,
            mock.patch.object(
                self.client, "_properties_for_local_evaluation"
            ) as local_person_properties,
            mock.patch.object(
                self.client, "_get_all_flags_and_payloads_locally"
            ) as local_evaluation,
            mock.patch.object(self.client, "load_feature_flags") as load_definitions,
            mock.patch.object(self.client, "_get_flags_decision") as remote_evaluation,
        ):
            flags = self.client.evaluate_flags(
                "user-1",
                groups={"organization": "org-1"},
                person_properties={"plan": "enterprise"},
                flag_keys=[],
            )

        self.assertIsInstance(flags, FeatureFlagEvaluations)
        self.assertEqual(flags.keys, [])
        self.assertEqual(flags._get_event_properties(), {})
        self.assertEqual(self.client.flag_cache.mock_calls, [])
        add_local_properties.assert_not_called()
        local_person_properties.assert_not_called()
        local_evaluation.assert_not_called()
        load_definitions.assert_not_called()
        remote_evaluation.assert_not_called()

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_does_not_fire_events_for_unaccessed_flags(
        self, patch_capture, patch_flags
    ):
        patch_flags.return_value = _flags_response_fixture()
        self.client.evaluate_flags("user-1")
        feature_flag_called = [
            c
            for c in patch_capture.call_args_list
            if c[0] and c[0][0] == "$feature_flag_called"
        ]
        self.assertEqual(len(feature_flag_called), 0)

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_empty_variant_is_disabled_but_renders_as_empty_string(
        self, patch_capture, patch_flags
    ):
        # sdk-specs: "Empty variant reads as disabled" and "An empty variant key
        # still renders as the empty string".
        patch_flags.return_value = {
            "flags": {"legacy-ui": {"key": "legacy-ui", "value": ""}},
        }
        flags = self.client.evaluate_flags("user-1")

        self.assertIs(flags.is_enabled("legacy-ui"), False)
        self.assertIs(flags.is_enabled("legacy-ui", default_value=True), False)
        self.assertEqual(flags.get_flag("legacy-ui"), "")
        self.assertEqual(patch_capture.call_count, 1)
        properties = patch_capture.call_args.kwargs["properties"]
        self.assertEqual(properties["$feature_flag_response"], "")
        self.assertEqual(properties["$feature/legacy-ui"], "")
        self.assertEqual(flags._get_event_properties(), {"$feature/legacy-ui": ""})

    @parameterized.expand(
        [
            ("boolean_flag_is_enabled", "boolean-flag", True),
            ("disabled_flag_is_disabled", "disabled-flag", False),
            ("variant_flag_is_enabled", "variant-flag", True),
        ]
    )
    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_is_enabled(self, _name, key, expected, patch_capture, patch_flags):
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")

        self.assertEqual(flags.is_enabled(key), expected)

        flag_called = [
            c
            for c in patch_capture.call_args_list
            if c[0]
            and c[0][0] == "$feature_flag_called"
            and c[1]["properties"]["$feature_flag"] == key
        ]
        self.assertEqual(len(flag_called), 1)

    @parameterized.expand(
        [
            ("default_false", False),
            ("default_true", True),
        ]
    )
    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_is_enabled_returns_default_value_for_missing_flag(
        self, _name, default_value, patch_capture, patch_flags
    ):
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")

        self.assertEqual(flags.is_enabled("missing-flag", default_value), default_value)

    @parameterized.expand(
        [
            ("disabled_flag_beats_default_true", "disabled-flag", True, False),
            ("boolean_flag_beats_default_false", "boolean-flag", False, True),
            ("variant_flag_beats_default_false", "variant-flag", False, True),
        ]
    )
    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_is_enabled_prefers_flag_value_over_default_value(
        self, _name, key, default_value, expected, patch_capture, patch_flags
    ):
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")

        self.assertEqual(flags.is_enabled(key, default_value), expected)

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_is_enabled_returns_default_value_when_flags_request_fails(
        self, patch_capture, patch_flags
    ):
        patch_flags.side_effect = Exception("flags request failed")
        flags = self.client.evaluate_flags("user-1")

        self.assertEqual(flags.keys, [])
        self.assertTrue(flags.is_enabled("boolean-flag", True))
        self.assertFalse(flags.is_enabled("boolean-flag"))

    @parameterized.expand(
        [
            (
                "variant_flag_returns_variant_string",
                "variant-flag",
                "variant-value",
                {
                    "$feature_flag_response": "variant-value",
                    "$feature_flag_id": 2,
                    "$feature_flag_version": 23,
                    "$feature_flag_reason": "Matched condition set 3",
                    "$feature_flag_request_id": "request-id-1",
                    "locally_evaluated": False,
                },
            ),
            (
                "boolean_flag_returns_true",
                "boolean-flag",
                True,
                {
                    "$feature_flag_response": True,
                    "$feature_flag_id": 1,
                    "$feature_flag_version": 12,
                    "locally_evaluated": False,
                },
            ),
            (
                "disabled_flag_returns_false",
                "disabled-flag",
                False,
                {"$feature_flag_response": False, "locally_evaluated": False},
            ),
        ]
    )
    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_get_flag_known_keys(
        self, _name, key, expected, expected_props, patch_capture, patch_flags
    ):
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")

        self.assertEqual(flags.get_flag(key), expected)

        by_key = {
            c[1]["properties"]["$feature_flag"]: c[1]["properties"]
            for c in patch_capture.call_args_list
            if c[0] and c[0][0] == "$feature_flag_called"
        }
        self.assertIn(key, by_key)
        for prop, value in expected_props.items():
            self.assertEqual(by_key[key][prop], value)

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_get_flag_missing_key_emits_flag_missing_error(
        self, patch_capture, patch_flags
    ):
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")

        self.assertIsNone(flags.get_flag("missing-flag"))

        by_key = {
            c[1]["properties"]["$feature_flag"]: c[1]["properties"]
            for c in patch_capture.call_args_list
            if c[0] and c[0][0] == "$feature_flag_called"
        }
        self.assertIsNone(by_key["missing-flag"]["$feature_flag_response"])
        self.assertEqual(by_key["missing-flag"]["$feature_flag_error"], "flag_missing")

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_errors_while_computing_flags_propagates_to_event(
        self, patch_capture, patch_flags
    ):
        # Response-level errors are combined with per-flag errors so each
        # $feature_flag_called event carries the granular error code(s).
        response = _flags_response_fixture()
        response["errorsWhileComputingFlags"] = True
        patch_flags.return_value = response

        flags = self.client.evaluate_flags("user-1")
        flags.is_enabled("boolean-flag")  # known flag — only response-level error
        flags.is_enabled("missing-flag")  # missing — both errors combined

        by_key = {
            c[1]["properties"]["$feature_flag"]: c[1]["properties"]
            for c in patch_capture.call_args_list
            if c[0] and c[0][0] == "$feature_flag_called"
        }
        self.assertEqual(
            by_key["boolean-flag"]["$feature_flag_error"],
            "errors_while_computing_flags",
        )
        self.assertEqual(
            by_key["missing-flag"]["$feature_flag_error"],
            "errors_while_computing_flags,flag_missing",
        )

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_dedupes_repeated_access(self, patch_capture, patch_flags):
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")

        flags.is_enabled("boolean-flag")
        flags.is_enabled("boolean-flag")
        flags.get_flag("boolean-flag")

        boolean_calls = [
            c
            for c in patch_capture.call_args_list
            if c[0]
            and c[0][0] == "$feature_flag_called"
            and c[1]["properties"]["$feature_flag"] == "boolean-flag"
        ]
        self.assertEqual(len(boolean_calls), 1)

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_get_flag_payload_does_not_fire_event(self, patch_capture, patch_flags):
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")

        self.assertEqual(flags.get_flag_payload("variant-flag"), {"key": "value"})
        self.assertIsNone(flags.get_flag_payload("missing-flag"))

        feature_flag_called = [
            c
            for c in patch_capture.call_args_list
            if c[0] and c[0][0] == "$feature_flag_called"
        ]
        self.assertEqual(len(feature_flag_called), 0)

    @mock.patch("posthog.client.flags")
    def test_forwards_flag_keys_to_request(self, patch_flags):
        patch_flags.return_value = _flags_response_fixture()

        self.client.evaluate_flags("user-1", flag_keys=["boolean-flag", "variant-flag"])

        kwargs = patch_flags.call_args.kwargs
        self.assertEqual(
            kwargs.get("flag_keys_to_evaluate"),
            ["boolean-flag", "variant-flag"],
        )

    @mock.patch("posthog.client.flags")
    def test_explicit_device_id_overrides_context(self, patch_flags):
        # Parity with the deprecated single-flag methods: callers can pass an
        # explicit device_id to bypass whatever the context resolver returns.
        patch_flags.return_value = _flags_response_fixture()

        self.client.evaluate_flags("user-1", device_id="explicit-device")

        self.assertEqual(
            patch_flags.call_args.kwargs.get("device_id"), "explicit-device"
        )

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_empty_distinct_id_returns_empty_snapshot_without_events(
        self, patch_capture, patch_flags
    ):
        flags = self.client.evaluate_flags()  # no distinct_id, no context
        self.assertEqual(flags.keys, [])
        flags.is_enabled("any-flag")
        flags.get_flag("any-flag")

        feature_flag_called = [
            c
            for c in patch_capture.call_args_list
            if c[0] and c[0][0] == "$feature_flag_called"
        ]
        self.assertEqual(len(feature_flag_called), 0)


class TestEvaluateFlagsLocalPayloads(unittest.TestCase):
    """Locally-evaluated payloads must be decoded the same way remote ones are,
    so a flag's payload type doesn't depend on where it happened to resolve."""

    def setUp(self):
        self.client = Client(FAKE_TEST_API_KEY, secret_key="test")
        self.client.feature_flags = [
            {
                "id": 1,
                "name": "Checkout",
                "key": "checkout",
                "active": True,
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": 100}],
                    "multivariate": {
                        "variants": [{"key": "blue", "rollout_percentage": 100}]
                    },
                    "payloads": {"blue": '{"copy": "new"}'},
                },
            },
            {
                "id": 2,
                "name": "Beta UI",
                "key": "beta-ui",
                "active": True,
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": 100}],
                    "payloads": {"true": '{"color": "green"}'},
                },
            },
            {
                "id": 3,
                "name": "Plain",
                "key": "plain-payload",
                "active": True,
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": 100}],
                    "payloads": {"true": "not json"},
                },
            },
        ]

    def tearDown(self):
        self.client.shutdown()

    @mock.patch("posthog.client.flags")
    def test_local_payloads_are_parsed(self, patch_flags):
        flags = self.client.evaluate_flags("user-1")

        self.assertEqual(flags.get_flag_payload("checkout"), {"copy": "new"})
        self.assertEqual(flags.get_flag_payload("beta-ui"), {"color": "green"})
        # /flags is not called because everything evaluated locally
        self.assertEqual(patch_flags.call_count, 0)

    @mock.patch("posthog.client.flags")
    def test_non_json_local_payload_returns_none(self, patch_flags):
        flags = self.client.evaluate_flags("user-1")

        self.assertIsNone(flags.get_flag_payload("plain-payload"))
        self.assertEqual(patch_flags.call_count, 0)

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_flag_called_event_carries_parsed_local_payload(
        self, patch_capture, patch_flags
    ):
        flags = self.client.evaluate_flags("user-1")
        flags.get_flag("checkout")

        feature_flag_called = [
            c
            for c in patch_capture.call_args_list
            if c[0] and c[0][0] == "$feature_flag_called"
        ]
        self.assertEqual(len(feature_flag_called), 1)
        properties = feature_flag_called[0][1]["properties"]
        self.assertEqual(properties["$feature_flag_payload"], {"copy": "new"})


class TestEvaluateFlagsLocalFlagIdentity(unittest.TestCase):
    """Locally-evaluated flags report the definition's id and version, the same
    properties remote ``/flags`` metadata supplies."""

    def setUp(self):
        self.client = Client(FAKE_TEST_API_KEY, secret_key="test")
        self.client.feature_flags = [
            _always_on_flag("local-flag", id=4211, version=7),
            _always_on_flag("unversioned-flag", id=4212),
        ]

    def tearDown(self):
        self.client.shutdown()

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_flag_called_event_carries_definition_id_and_version(
        self, patch_capture, patch_flags
    ):
        flags = self.client.evaluate_flags("user-1")
        flags.is_enabled("local-flag")
        flags.get_flag("unversioned-flag")

        patch_flags.assert_not_called()
        properties = _flag_called_properties(patch_capture)
        self.assertTrue(properties["local-flag"]["locally_evaluated"])
        self.assertEqual(properties["local-flag"]["$feature_flag_id"], 4211)
        self.assertEqual(properties["local-flag"]["$feature_flag_version"], 7)
        self.assertEqual(properties["unversioned-flag"]["$feature_flag_id"], 4212)
        self.assertNotIn("$feature_flag_version", properties["unversioned-flag"])


class TestEvaluateFlagsMissingLocalDefinition(unittest.TestCase):
    def setUp(self):
        self.client = Client(FAKE_TEST_API_KEY, secret_key="test")
        self.client.feature_flags = [
            {
                "id": 1,
                "name": "Local flag",
                "key": "local-flag",
                "active": True,
                "filters": {"groups": [{"properties": [], "rollout_percentage": 100}]},
            }
        ]

    def tearDown(self):
        self.client.shutdown()

    @staticmethod
    def _remote_response():
        return {
            "flags": {
                "local-flag": {"enabled": False, "variant": None},
                "remote-only": {"enabled": True, "variant": None},
                "unrequested": {"enabled": True, "variant": None},
            }
        }

    @mock.patch("posthog.client.flags")
    def test_missing_requested_key_triggers_one_scoped_fallback(self, patch_flags):
        patch_flags.return_value = self._remote_response()
        requested_keys = ["local-flag", "remote-only"]

        flags = self.client.evaluate_flags("user-1", flag_keys=requested_keys)

        self.assertEqual(set(flags.keys), set(requested_keys))
        self.assertTrue(flags.get_flag("local-flag"))
        self.assertTrue(flags.get_flag("remote-only"))
        patch_flags.assert_called_once()
        self.assertEqual(
            patch_flags.call_args.kwargs["flag_keys_to_evaluate"], requested_keys
        )

    @mock.patch("posthog.client.flags")
    def test_missing_requested_key_is_omitted_for_local_only_evaluation(
        self, patch_flags
    ):
        patch_flags.return_value = self._remote_response()

        flags = self.client.evaluate_flags(
            "user-1",
            flag_keys=["local-flag", "remote-only"],
            only_evaluate_locally=True,
        )

        self.assertEqual(flags.keys, ["local-flag"])
        self.assertTrue(flags.get_flag("local-flag"))
        self.assertIsNone(flags.get_flag("remote-only"))
        patch_flags.assert_not_called()

    @mock.patch("posthog.client.flags")
    def test_server_missing_key_falls_back_once_per_evaluation_call(self, patch_flags):
        patch_flags.return_value = {"flags": {}}
        requested_keys = ["local-flag", "typo-flag"]

        first = self.client.evaluate_flags("user-1", flag_keys=requested_keys)
        second = self.client.evaluate_flags("user-1", flag_keys=requested_keys)

        for flags in (first, second):
            self.assertEqual(flags.keys, ["local-flag"])
            self.assertTrue(flags.get_flag("local-flag"))
            self.assertIsNone(flags.get_flag("typo-flag"))
        self.assertEqual(patch_flags.call_count, 2)
        for call in patch_flags.call_args_list:
            self.assertEqual(call.kwargs["flag_keys_to_evaluate"], requested_keys)


class TestEvaluateFlagsLocalDeviceBucketing(unittest.TestCase):
    def setUp(self):
        self.client = Client(FAKE_TEST_API_KEY)
        self.client.feature_flags = [
            {
                "id": 1,
                "key": "device-bucketed-flag",
                "active": True,
                "filters": {
                    "bucketing_identifier": "device_id",
                    # user-1 hashes above 50%, while both test device IDs hash below
                    # 50%, so these assertions prove device bucketing is used.
                    "groups": [{"properties": [], "rollout_percentage": 50}],
                },
            }
        ]

    def tearDown(self):
        self.client.shutdown()

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_explicit_device_id_is_used_for_local_evaluation(
        self, _patch_capture, patch_flags
    ):
        flags = self.client.evaluate_flags(
            "user-1",
            device_id="explicit-device",
            only_evaluate_locally=True,
        )

        self.assertTrue(flags.get_flag("device-bucketed-flag"))
        patch_flags.assert_not_called()

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_context_device_id_is_used_for_local_evaluation(
        self, _patch_capture, patch_flags
    ):
        from posthog.contexts import new_context, set_context_device_id

        with new_context():
            set_context_device_id("context-device-0")
            flags = self.client.evaluate_flags("user-1", only_evaluate_locally=True)

        self.assertTrue(flags.get_flag("device-bucketed-flag"))
        patch_flags.assert_not_called()


def _always_on_flag(key, **extra):
    return {
        "id": 1,
        "key": key,
        "active": True,
        "filters": {"groups": [{"properties": [], "rollout_percentage": 100}]},
        **extra,
    }


def _flag_with(key, *properties, **extra):
    flag = _always_on_flag(key, **extra)
    flag["filters"]["groups"][0]["properties"] = list(properties)
    return flag


def _depends_on(key):
    return {
        "key": key,
        "type": "flag",
        "value": True,
        "operator": "flag_evaluates_to",
        "dependency_chain": [key],
    }


_PLAN_IS_PRO = {"key": "plan", "operator": "exact", "value": "pro", "type": "person"}
_STATIC_COHORT = {"key": "id", "type": "cohort", "value": 42}


def _flag_called_properties(patch_capture):
    return {
        c[1]["properties"]["$feature_flag"]: c[1]["properties"]
        for c in patch_capture.call_args_list
        if c[0] and c[0][0] == "$feature_flag_called"
    }


class TestEvaluateFlagsUnresolved(unittest.TestCase):
    """Mirrors the ``@unresolved_flags_capable`` scenarios of the evaluate-flags spec."""

    def setUp(self):
        self.client = Client(FAKE_TEST_API_KEY, secret_key="test")
        self.client.feature_flags = [
            _always_on_flag("beta-ui"),
            _always_on_flag("checkout", ensure_experience_continuity=True),
        ]

    def tearDown(self):
        self.client.shutdown()

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_local_only_reports_experience_continuity_flag(
        self, patch_capture, patch_flags
    ):
        flags = self.client.evaluate_flags("user-123", only_evaluate_locally=True)

        self.assertEqual(flags.keys, ["beta-ui"])
        self.assertEqual(
            dict(flags.unresolved_flags),
            {"checkout": UnresolvedFlagReason.EXPERIENCE_CONTINUITY},
        )
        self.assertEqual(flags.unresolved_flags["checkout"], "experience_continuity")
        patch_flags.assert_not_called()
        self.assertEqual(_flag_called_properties(patch_capture), {})
        self.assertEqual(flags.only_accessed().keys, [])
        self.assertEqual(dict(flags.only(["beta-ui", "checkout"]).unresolved_flags), {})
        self.assertIs(flags.get_flag("beta-ui"), True)

    @mock.patch("posthog.client.flags")
    def test_unresolved_flags_is_read_only(self, _patch_flags):
        flags = self.client.evaluate_flags("user-123", only_evaluate_locally=True)

        with self.assertRaises(TypeError):
            flags.unresolved_flags["beta-ui"] = UnresolvedFlagReason.MISSING_CONTEXT  # type: ignore[index]

    @parameterized.expand(
        [
            (
                "missing_person_property",
                _flag_with("checkout", _PLAN_IS_PRO),
                {},
                UnresolvedFlagReason.MISSING_CONTEXT,
            ),
            (
                "device_bucketed_without_device_id",
                _always_on_flag("checkout", bucketing_identifier="device_id"),
                {},
                UnresolvedFlagReason.MISSING_CONTEXT,
            ),
            (
                "unrecognized_operator",
                _flag_with(
                    "checkout",
                    {
                        "key": "plan",
                        "operator": "bogus",
                        "value": "x",
                        "type": "person",
                    },
                ),
                {"person_properties": {"plan": "enterprise"}},
                UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
            ),
            (
                "static_cohort",
                _flag_with("checkout", _STATIC_COHORT),
                {},
                UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
            ),
            (
                "static_cohort_and_missing_property",
                _flag_with("checkout", _STATIC_COHORT, _PLAN_IS_PRO),
                {},
                UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
            ),
            (
                "missing_property_and_static_cohort",
                _flag_with("checkout", _PLAN_IS_PRO, _STATIC_COHORT),
                {},
                UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
            ),
            (
                "device_bucketed_with_static_cohort",
                _flag_with(
                    "checkout", _STATIC_COHORT, bucketing_identifier="device_id"
                ),
                {},
                UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
            ),
        ]
    )
    @mock.patch("posthog.client.flags")
    def test_each_inconclusive_cause_reports_its_reason(
        self, _name, checkout, call_kwargs, reason, patch_flags
    ):
        self.client.feature_flags = [
            {**checkout, "ensure_experience_continuity": False}
        ]

        flags = self.client.evaluate_flags(
            "user-123", only_evaluate_locally=True, **call_kwargs
        )

        self.assertNotIn("checkout", flags.keys)
        self.assertEqual(dict(flags.unresolved_flags), {"checkout": reason})
        patch_flags.assert_not_called()

    @mock.patch("posthog.client.flags")
    def test_flag_blocked_by_unresolved_dependency_reports_the_dependency(
        self, _patch_flags
    ):
        self.client.feature_flags = [
            _always_on_flag("checkout", ensure_experience_continuity=True),
            _flag_with("beta-ui", _depends_on("checkout")),
        ]

        flags = self.client.evaluate_flags(
            "user-123", flag_keys=["beta-ui"], only_evaluate_locally=True
        )

        self.assertNotIn("beta-ui", flags.keys)
        self.assertEqual(
            dict(flags.unresolved_flags),
            {"beta-ui": UnresolvedFlagReason.UNRESOLVED_DEPENDENCY},
        )

    @mock.patch("posthog.client.flags")
    def test_dependency_in_scope_carries_its_own_reason(self, _patch_flags):
        self.client.feature_flags = [
            _flag_with("checkout", _PLAN_IS_PRO),
            _flag_with("beta-ui", _depends_on("checkout")),
        ]

        flags = self.client.evaluate_flags("user-123", only_evaluate_locally=True)

        self.assertEqual(
            dict(flags.unresolved_flags),
            {
                "checkout": UnresolvedFlagReason.MISSING_CONTEXT,
                "beta-ui": UnresolvedFlagReason.UNRESOLVED_DEPENDENCY,
            },
        )

    @mock.patch("posthog.client.flags")
    def test_flag_depending_on_flag_without_definition_is_unsupported_definition(
        self, _patch_flags
    ):
        self.client.feature_flags = [_flag_with("beta-ui", _depends_on("checkout"))]

        flags = self.client.evaluate_flags(
            "user-123", flag_keys=["beta-ui"], only_evaluate_locally=True
        )

        self.assertNotIn("beta-ui", flags.keys)
        self.assertEqual(
            dict(flags.unresolved_flags),
            {"beta-ui": UnresolvedFlagReason.UNSUPPORTED_DEFINITION},
        )

    @staticmethod
    def _target_depending_on(dep_property):
        """``target`` is ``a`` when ``dep`` is true, and ``b`` for everyone else."""
        target = _always_on_flag("target")
        target["filters"] = {
            "groups": [
                {
                    "properties": [_depends_on("dep")],
                    "rollout_percentage": 100,
                    "variant": "a",
                },
                {"properties": [], "rollout_percentage": 100, "variant": "b"},
            ],
            "multivariate": {
                "variants": [
                    {"key": "a", "rollout_percentage": 50},
                    {"key": "b", "rollout_percentage": 50},
                ]
            },
        }
        return [_flag_with("dep", dep_property), target]

    @parameterized.expand([("all_flags", None), ("target_only", ["target"])])
    @mock.patch("posthog.client.flags")
    def test_dependency_that_needs_the_server_falls_back_to_the_server(
        self, _name, flag_keys, patch_flags
    ):
        self.client.feature_flags = self._target_depending_on(
            {"key": "id", "type": "cohort", "value": 999}
        )
        patch_flags.return_value = {
            "flags": {"target": {"enabled": True, "variant": "a"}}
        }

        flags = self.client.evaluate_flags("user-123", flag_keys=flag_keys)

        self.assertEqual(flags.get_flag("target"), "a")
        patch_flags.assert_called_once()

    @parameterized.expand(
        [
            ("not_an_object", "not-a-filter"),
            ("dependency_without_key", {**_depends_on("dep"), "key": None}),
        ]
    )
    @mock.patch("posthog.client.flags")
    def test_dependency_that_needs_the_server_falls_back_despite_malformed_later_condition(
        self, _name, malformed_filter, patch_flags
    ):
        dep, target = self._target_depending_on(
            {"key": "id", "type": "cohort", "value": 999}
        )
        target["filters"]["groups"][1]["properties"] = [malformed_filter]
        self.client.feature_flags = [dep, target]
        patch_flags.return_value = {
            "flags": {"target": {"enabled": True, "variant": "a"}}
        }

        with mock.patch.object(self.client.log, "exception") as patch_exception:
            flags = self.client.evaluate_flags("user-123", flag_keys=["target"])

        self.assertEqual(flags.get_flag("target"), "a")
        patch_flags.assert_called_once()
        patch_exception.assert_not_called()

    @mock.patch("posthog.client.flags")
    def test_dependency_that_needs_the_server_leaves_flag_unresolved_locally(
        self, patch_flags
    ):
        self.client.feature_flags = self._target_depending_on(
            {"key": "id", "type": "cohort", "value": 999}
        )

        flags = self.client.evaluate_flags("user-123", only_evaluate_locally=True)

        self.assertNotIn("target", flags.keys)
        self.assertEqual(
            dict(flags.unresolved_flags),
            {
                "dep": UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
                "target": UnresolvedFlagReason.UNRESOLVED_DEPENDENCY,
            },
        )
        patch_flags.assert_not_called()

    @mock.patch("posthog.client.flags")
    def test_dependency_resolved_locally_picks_its_condition(self, patch_flags):
        self.client.feature_flags = self._target_depending_on(_PLAN_IS_PRO)

        flags = self.client.evaluate_flags(
            "user-123", person_properties={"plan": "pro"}
        )

        self.assertEqual(flags.get_flag("target"), "a")
        patch_flags.assert_not_called()

    @parameterized.expand([(True,), (False,)])
    @mock.patch("posthog.client.flags")
    def test_flag_resolved_by_remote_fallback_is_not_unresolved(
        self, enabled, patch_flags
    ):
        patch_flags.return_value = {
            "flags": {"checkout": {"enabled": enabled, "variant": None}}
        }

        flags = self.client.evaluate_flags("user-123")

        self.assertIs(flags.get_flag("checkout"), enabled)
        self.assertEqual(sorted(flags.keys), ["beta-ui", "checkout"])
        self.assertEqual(dict(flags.unresolved_flags), {})
        patch_flags.assert_called_once()

    @mock.patch("posthog.client.flags")
    def test_malformed_remote_fallback_is_not_unresolved(self, patch_flags):
        patch_flags.return_value = {
            "flags": {
                "checkout": {
                    "enabled": True,
                    "metadata": {"version": True},
                }
            }
        }

        flags = self.client.evaluate_flags("user-123")

        self.assertIs(flags.get_flag("checkout", send_feature_flag_events=False), False)
        self.assertEqual(sorted(flags.keys), ["beta-ui", "checkout"])
        self.assertEqual(dict(flags.unresolved_flags), {})
        patch_flags.assert_called_once()

    @parameterized.expand([(None,), (False,), (True,)])
    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_failed_remote_fallback_preserves_unresolved_reason(
        self, error_bit, patch_capture, patch_flags
    ):
        response = {
            "flags": {
                key: {
                    "enabled": False,
                    "failed": True,
                    "metadata": {"payload": '"placeholder"'},
                }
                for key in ("checkout", "remote-only")
            }
        }
        if error_bit is not None:
            response["errorsWhileComputingFlags"] = error_bit
        patch_flags.return_value = response

        flags = self.client.evaluate_flags("user-123")

        self.assertEqual(
            dict(flags.unresolved_flags),
            {"checkout": UnresolvedFlagReason.EXPERIENCE_CONTINUITY},
        )
        self.assertEqual(flags.keys, ["beta-ui"])
        self.assertIsNone(flags.get_flag("checkout", send_feature_flag_events=False))
        self.assertTrue(
            flags.is_enabled("checkout", True, send_feature_flag_events=False)
        )
        self.assertIsNone(flags.get_flag_payload("checkout"))
        self.assertNotIn("$feature/checkout", flags._get_event_properties())
        self.assertEqual(dict(flags.only(["checkout"]).unresolved_flags), {})
        self.assertEqual(dict(flags.only_accessed().unresolved_flags), {})
        patch_capture.assert_not_called()
        flags.is_enabled("checkout", True)
        flags.get_flag("checkout")
        flags.get_flag("remote-only")
        properties = _flag_called_properties(patch_capture)
        expected_errors = "evaluation_failed,local_evaluation_inconclusive"
        remote_errors = "evaluation_failed"
        if error_bit:
            expected_errors = "errors_while_computing_flags," + expected_errors
            remote_errors = "errors_while_computing_flags," + remote_errors
        self.assertEqual(properties["checkout"]["$feature_flag_error"], expected_errors)
        self.assertIsNone(properties["checkout"]["$feature_flag_response"])
        self.assertEqual(
            properties["remote-only"]["$feature_flag_error"], remote_errors
        )
        self.assertEqual(patch_capture.call_count, 2)
        patch_flags.assert_called_once()

    @parameterized.expand(
        [
            (
                "request_fails",
                Exception("flags request failed"),
                {},
                "local_evaluation_inconclusive",
            ),
            ("returns_no_flags", None, {}, "local_evaluation_inconclusive"),
            (
                "errors_while_computing",
                None,
                {"errorsWhileComputingFlags": True},
                "errors_while_computing_flags,local_evaluation_inconclusive",
            ),
        ]
    )
    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_flag_left_without_remote_value_is_unresolved(
        self,
        _name,
        side_effect,
        extra_response,
        expected_error,
        patch_capture,
        patch_flags,
    ):
        patch_flags.side_effect = side_effect
        patch_flags.return_value = {"flags": {}, **extra_response}

        flags = self.client.evaluate_flags("user-123")

        self.assertNotIn("checkout", flags.keys)
        self.assertEqual(
            dict(flags.unresolved_flags),
            {"checkout": UnresolvedFlagReason.EXPERIENCE_CONTINUITY},
        )
        flags.is_enabled("checkout")
        properties = _flag_called_properties(patch_capture)["checkout"]
        self.assertEqual(properties["$feature_flag_error"], expected_error)

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_key_without_local_definition_is_missing_not_unresolved(
        self, patch_capture, patch_flags
    ):
        self.client.feature_flags = [_always_on_flag("beta-ui")]
        patch_flags.return_value = {"flags": {}}

        flags = self.client.evaluate_flags(
            "user-123", flag_keys=["beta-ui", "typo-flag"]
        )
        flags.is_enabled("typo-flag")

        self.assertEqual(dict(flags.unresolved_flags), {})
        properties = _flag_called_properties(patch_capture)["typo-flag"]
        self.assertEqual(properties["$feature_flag_error"], "flag_missing")

    @mock.patch("posthog.client.flags")
    def test_flag_outside_requested_keys_is_not_unresolved(self, patch_flags):
        flags = self.client.evaluate_flags("user-123", flag_keys=["beta-ui"])

        self.assertEqual(flags.keys, ["beta-ui"])
        self.assertTrue(flags.is_enabled("beta-ui"))
        self.assertEqual(dict(flags.unresolved_flags), {})
        patch_flags.assert_not_called()

    @mock.patch("posthog.client.flags")
    def test_inactive_flag_is_false_not_unresolved(self, patch_flags):
        self.client.feature_flags = [
            _always_on_flag("checkout", active=False, ensure_experience_continuity=True)
        ]

        flags = self.client.evaluate_flags("user-123", only_evaluate_locally=True)

        self.assertEqual(flags.keys, ["checkout"])
        self.assertIs(flags.get_flag("checkout"), False)
        self.assertEqual(dict(flags.unresolved_flags), {})
        patch_flags.assert_not_called()

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_reading_remote_resolved_flag_reports_no_error(
        self, patch_capture, patch_flags
    ):
        patch_flags.return_value = {
            "flags": {"checkout": {"enabled": True, "variant": None}}
        }

        flags = self.client.evaluate_flags("user-123")

        self.assertTrue(flags.is_enabled("checkout"))
        properties = _flag_called_properties(patch_capture)["checkout"]
        self.assertIs(properties["$feature_flag_response"], True)
        self.assertNotIn("$feature_flag_error", properties)

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_reading_unresolved_flag_reports_local_evaluation_inconclusive(
        self, patch_capture, _patch_flags
    ):
        flags = self.client.evaluate_flags("user-123", only_evaluate_locally=True)

        self.assertFalse(flags.is_enabled("checkout"))
        properties = _flag_called_properties(patch_capture)["checkout"]
        self.assertEqual(
            properties["$feature_flag_error"], "local_evaluation_inconclusive"
        )

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_filtered_snapshots_carry_no_unresolved_flags(
        self, patch_capture, _patch_flags
    ):
        flags = self.client.evaluate_flags("user-123", only_evaluate_locally=True)
        flags.is_enabled("beta-ui")

        for filtered in (flags.only(["beta-ui"]), flags.only_accessed()):
            self.assertEqual(dict(filtered.unresolved_flags), {})
            filtered.get_flag("checkout")
            properties = _flag_called_properties(patch_capture)["checkout"]
            self.assertEqual(properties["$feature_flag_error"], "flag_missing")
        self.assertEqual(
            dict(flags.unresolved_flags),
            {"checkout": UnresolvedFlagReason.EXPERIENCE_CONTINUITY},
        )

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_unexpected_error_is_missing_not_unresolved(
        self, patch_capture, _patch_flags
    ):
        broken = _always_on_flag("checkout")
        broken["filters"]["groups"][0]["rollout_percentage"] = "abc"
        self.client.feature_flags = [broken]

        flags = self.client.evaluate_flags("user-123", only_evaluate_locally=True)
        flags.is_enabled("checkout")

        self.assertEqual(dict(flags.unresolved_flags), {})
        properties = _flag_called_properties(patch_capture)["checkout"]
        self.assertEqual(properties["$feature_flag_error"], "flag_missing")

    @mock.patch("posthog.client.flags")
    def test_filter_that_does_not_match_resolves_flag_locally(self, patch_flags):
        self.client.feature_flags = [
            _flag_with(
                "checkout",
                _STATIC_COHORT,
                {"key": "plan", "operator": "exact", "value": "free"},
            )
        ]

        flags = self.client.evaluate_flags(
            "user-123", person_properties={"plan": "pro"}
        )

        self.assertIs(flags.get_flag("checkout"), False)
        self.assertEqual(dict(flags.unresolved_flags), {})
        patch_flags.assert_not_called()


class TestUnresolvableFlagWarning(unittest.TestCase):
    """Mirrors the ``@unresolvable_flag_warning_capable`` scenarios of the evaluate-flags spec."""

    def _client(self, **kwargs):
        client = Client(
            FAKE_TEST_API_KEY,
            # A key no other test uses, so a poller leaked by another module never matches it.
            secret_key="test-unresolvable-flag-warning",
            poll_interval=0,
            send=False,
            **kwargs,
        )
        self.addCleanup(client.shutdown)
        return client

    @staticmethod
    def _definitions(*flags):
        return {"flags": list(flags), "group_type_mapping": {}, "cohorts": {}}

    @staticmethod
    def _refresh(client, response):
        with mock.patch("posthog.client.get", return_value=response):
            client._load_feature_flags()

    def _refresh_with(self, client, *flags):
        self._refresh(
            client,
            GetResponse(data=self._definitions(*flags), etag=None, not_modified=False),
        )

    @staticmethod
    def _warnings(logs, key, reason):
        return [
            record
            for record in logs.records
            if record.levelno == logging.WARNING
            and f"(reason: {reason})" in record.getMessage()
            and key in record.getMessage()
        ]

    @parameterized.expand(
        [("unchanged_definitions",), ("not_modified",), ("shared_cache_load",)]
    )
    @mock.patch("posthog.client.flags")
    def test_loading_never_resolvable_definition_logs_one_warning(
        self, refresh_result, patch_flags
    ):
        definitions = self._definitions(
            _always_on_flag("checkout", ensure_experience_continuity=True),
            _always_on_flag("beta-ui"),
        )
        cache_provider = mock.Mock()
        cache_provider.should_fetch_flag_definitions.return_value = False
        cache_provider.get_flag_definitions.return_value = definitions
        client = self._client(
            flag_definition_cache_provider=(
                cache_provider if refresh_result == "shared_cache_load" else None
            )
        )
        self.assertFalse(client.debug)

        with self.assertLogs("posthog", level=logging.DEBUG) as logs:
            if refresh_result == "shared_cache_load":
                client._load_feature_flags()
                client._load_feature_flags()
            else:
                self._refresh(
                    client,
                    GetResponse(data=definitions, etag="etag-1", not_modified=False),
                )
                self._refresh(
                    client,
                    GetResponse(data=None, etag="etag-1", not_modified=True)
                    if refresh_result == "not_modified"
                    else GetResponse(
                        data=definitions, etag="etag-2", not_modified=False
                    ),
                )

        warnings_logged = self._warnings(logs, "checkout", "experience_continuity")
        self.assertEqual(len(warnings_logged), 1)
        self.assertNotIn("beta-ui", warnings_logged[0].getMessage())
        self.assertTrue(client.log.isEnabledFor(logging.WARNING))
        patch_flags.assert_not_called()

    @mock.patch("posthog.client.flags")
    def test_changed_definition_logs_warning_again(self, patch_flags):
        client = self._client()
        checkout = _always_on_flag("checkout", ensure_experience_continuity=True)

        with self.assertLogs("posthog", level=logging.WARNING) as logs:
            self._refresh_with(client, checkout)
            self._refresh_with(client, {**checkout, "id": 2})

        self.assertEqual(
            len(self._warnings(logs, "checkout", "experience_continuity")), 2
        )
        patch_flags.assert_not_called()

    def test_change_to_another_flag_does_not_repeat_warning(self):
        client = self._client()
        checkout = _always_on_flag("checkout", ensure_experience_continuity=True)

        with self.assertLogs("posthog", level=logging.WARNING) as logs:
            self._refresh_with(client, checkout, _always_on_flag("beta-ui"))
            self._refresh_with(client, checkout, _always_on_flag("beta-ui", id=2))

        self.assertEqual(
            len(self._warnings(logs, "checkout", "experience_continuity")), 1
        )

    @parameterized.expand(
        [
            ("static_cohort", _flag_with("checkout", _STATIC_COHORT)),
            (
                "unknown_operator",
                _flag_with(
                    "checkout", {"key": "plan", "operator": "bogus", "value": "x"}
                ),
            ),
            (
                "malformed_value",
                _flag_with(
                    "checkout",
                    {"key": "since", "operator": "is_date_after", "value": "x"},
                ),
            ),
            ("missing_dependency", _flag_with("checkout", _depends_on("missing"))),
            (
                "circular_dependency",
                _flag_with(
                    "checkout", {**_depends_on("checkout"), "dependency_chain": []}
                ),
            ),
        ]
    )
    def test_unsupported_definition_logs_warning(self, _name, checkout):
        client = self._client()

        with self.assertLogs("posthog", level=logging.WARNING) as logs:
            self._refresh_with(client, checkout)
            self._refresh_with(client, checkout)

        self.assertEqual(
            len(self._warnings(logs, "checkout", "unsupported_definition")), 1
        )

    @parameterized.expand(
        [
            ("non_object", []),
            ("unknown_group_type", {"type": "XOR", "values": []}),
            ("non_list_values", {"type": "AND", "values": {}}),
            ("non_object_entry", {"type": "AND", "values": [42]}),
            (
                "nested_unsupported_leaf",
                {
                    "type": "OR",
                    "values": [
                        {
                            "type": "AND",
                            "values": [
                                {"key": "plan", "operator": "bogus", "value": "pro"}
                            ],
                        }
                    ],
                },
            ),
        ]
    )
    @mock.patch("posthog.client.flags")
    def test_malformed_dynamic_cohort_warns_and_remains_unresolved(
        self, _name, cohort, patch_flags
    ):
        client = self._client()
        definitions = self._definitions(
            _flag_with("checkout", {"type": "cohort", "value": 42})
        )
        definitions["cohorts"] = {"42": cohort}

        with self.assertLogs("posthog", level=logging.WARNING) as logs:
            self._refresh(
                client, GetResponse(data=definitions, etag=None, not_modified=False)
            )
        self.assertEqual(
            len(self._warnings(logs, "checkout", "unsupported_definition")), 1
        )
        snapshot = client.evaluate_flags(
            "user", person_properties={"plan": "pro"}, only_evaluate_locally=True
        )
        self.assertEqual(snapshot.keys, [])
        self.assertEqual(
            dict(snapshot.unresolved_flags),
            {"checkout": UnresolvedFlagReason.UNSUPPORTED_DEFINITION},
        )
        patch_flags.assert_not_called()

    @parameterized.expand(
        [
            ("canonical_empty", {}),
            (
                "nested_supported_group",
                {
                    "type": "AND",
                    "values": [
                        {},
                        {
                            "type": "OR",
                            "values": [{"key": "plan", "value": "pro"}],
                        },
                    ],
                },
            ),
        ]
    )
    @mock.patch("posthog.client.flags")
    def test_supported_dynamic_cohort_does_not_warn_or_fall_back(
        self, _name, cohort, patch_flags
    ):
        client = self._client()
        definitions = self._definitions(
            _flag_with("checkout", {"type": "cohort", "value": 42})
        )
        definitions["cohorts"] = {"42": cohort}

        with self.assertNoLogs("posthog", level=logging.WARNING):
            self._refresh(
                client, GetResponse(data=definitions, etag=None, not_modified=False)
            )
        snapshot = client.evaluate_flags(
            "user", person_properties={"plan": "pro"}, only_evaluate_locally=True
        )
        self.assertIs(
            snapshot.get_flag("checkout", send_feature_flag_events=False), True
        )
        self.assertEqual(dict(snapshot.unresolved_flags), {})
        patch_flags.assert_not_called()

    def test_does_not_warn_for_flags_that_depend_on_the_call(self):
        client = self._client()

        with self.assertLogs("posthog", level=logging.WARNING) as logs:
            self._refresh_with(
                client,
                _always_on_flag("continuity", ensure_experience_continuity=True),
                _always_on_flag(
                    "inactive", active=False, ensure_experience_continuity=True
                ),
                _flag_with("needs-plan", _PLAN_IS_PRO),
                _flag_with("dependent", _depends_on("continuity")),
            )

        messages = " ".join(record.getMessage() for record in logs.records)
        self.assertIn("continuity", messages)
        for key in ("inactive", "needs-plan", "dependent"):
            self.assertNotIn(key, messages)

    def test_malformed_flag_does_not_block_other_warnings(self):
        client = self._client()
        broken = {"key": "broken", "active": True, "filters": {"groups": [None]}}

        with self.assertLogs("posthog", level=logging.WARNING) as logs:
            self._refresh_with(
                client,
                broken,
                _always_on_flag("checkout", ensure_experience_continuity=True),
            )

        self.assertEqual(
            len(self._warnings(logs, "checkout", "experience_continuity")), 1
        )

    def test_removed_flag_is_forgotten_and_warns_again_when_it_returns(self):
        client = self._client()
        checkout = _always_on_flag("checkout", ensure_experience_continuity=True)

        with self.assertLogs("posthog", level=logging.WARNING) as logs:
            self._refresh_with(client, checkout)
            self._refresh_with(client, _always_on_flag("beta-ui"))
            self.assertEqual(client._warned_unresolvable_flags, {})
            self._refresh_with(client, checkout)

        self.assertEqual(
            len(self._warnings(logs, "checkout", "experience_continuity")), 2
        )

    def _refresh_from(self, client, source, *flags):
        definitions = json.loads(json.dumps(self._definitions(*flags)))
        if source == "api":
            self._refresh(
                client,
                GetResponse(data=definitions, etag="etag-1", not_modified=False),
            )
        else:
            cache_provider = mock.Mock()
            cache_provider.should_fetch_flag_definitions.return_value = False
            cache_provider.get_flag_definitions.return_value = definitions
            with (
                mock.patch.object(
                    client, "_flag_definition_cache_provider", cache_provider
                ),
                mock.patch("posthog.client.get") as get,
            ):
                client._load_feature_flags()
                # Pollers left running by other test modules share the patched
                # module-level `get`, so only this client's key counts.
                own_calls = [
                    call
                    for call in get.call_args_list
                    if call.args and call.args[0] == client.personal_api_key
                ]
                self.assertEqual(own_calls, [])

    @staticmethod
    def _never_resolvable_flag(key, reason, **kwargs):
        flag = (
            _always_on_flag(key, ensure_experience_continuity=True)
            if reason == "experience_continuity"
            else _flag_with(key, _STATIC_COHORT)
        )
        return {**flag, "version": 7, **kwargs}

    @parameterized.expand(
        [
            (source, reason, runtime_name, runtime_fields)
            for source in ("api", "cache")
            for reason in ("experience_continuity", "unsupported_definition")
            for runtime_name, runtime_fields in (
                ("client", {"evaluation_runtime": "client"}),
                ("server", {"evaluation_runtime": "server"}),
                ("all", {"evaluation_runtime": "all"}),
                ("null", {"evaluation_runtime": None}),
                ("absent", {}),
            )
        ]
    )
    @mock.patch("posthog.client.flags")
    def test_warning_runtime_json_semantics_and_deduplication(
        self, source, reason, runtime_name, runtime_fields, patch_flags
    ):
        client = self._client()
        checkout = self._never_resolvable_flag("checkout", reason, **runtime_fields)
        with self.assertLogs("posthog", level=logging.DEBUG) as logs:
            self._refresh_from(client, source, checkout)
            self._refresh_from(client, source, checkout)
            if source == "api":
                self._refresh(
                    client,
                    GetResponse(data=None, etag="etag-1", not_modified=True),
                )

        self.assertEqual(
            len(self._warnings(logs, "checkout", reason)),
            0 if runtime_name == "client" else 1,
        )
        self.assertEqual(client.feature_flags, [checkout])
        self.assertEqual(
            set(client._warned_unresolvable_flags),
            set() if runtime_name == "client" else {"checkout"},
        )
        patch_flags.assert_not_called()

    @parameterized.expand([("api",), ("cache",)])
    @mock.patch("posthog.client.flags")
    def test_mixed_runtime_warning_counts_and_names(self, source, patch_flags):
        client = self._client()
        definitions = [
            self._never_resolvable_flag(f"{reason}-{runtime_name}", reason, **fields)
            for reason in ("experience_continuity", "unsupported_definition")
            for runtime_name, fields in (
                ("client", {"evaluation_runtime": "client"}),
                ("server", {"evaluation_runtime": "server"}),
                ("all", {"evaluation_runtime": "all"}),
                ("null", {"evaluation_runtime": None}),
                ("absent", {}),
            )
        ]
        with self.assertLogs("posthog", level=logging.WARNING) as logs:
            self._refresh_from(client, source, *definitions)
            self._refresh_from(client, source, *definitions)

        self.assertEqual(len(logs.records), 2)
        for reason in ("experience_continuity", "unsupported_definition"):
            messages = self._warnings(logs, reason, reason)
            self.assertEqual(len(messages), 1)
            message = messages[0].getMessage()
            self.assertIn("4 flag(s)", message)
            self.assertNotIn(f"{reason}-client", message)
            for runtime_name in ("server", "all", "null", "absent"):
                self.assertIn(f"{reason}-{runtime_name}", message)
        self.assertEqual(client.feature_flags, definitions)
        patch_flags.assert_not_called()

    @parameterized.expand(
        [
            (source, reason, runtime_name, runtime_fields)
            for source in ("api", "cache")
            for reason in ("experience_continuity", "unsupported_definition")
            for runtime_name, runtime_fields in (
                ("server", {"evaluation_runtime": "server"}),
                ("all", {"evaluation_runtime": "all"}),
                ("null", {"evaluation_runtime": None}),
                ("absent", {}),
            )
        ]
    )
    @mock.patch("posthog.client.flags")
    def test_client_runtime_forgets_history_before_nonclient_return(
        self, source, reason, runtime_name, runtime_fields, patch_flags
    ):
        client = self._client()
        server = self._never_resolvable_flag(
            "checkout", reason, evaluation_runtime="server"
        )
        client_only = {**server, "evaluation_runtime": "client"}
        returning = self._never_resolvable_flag("checkout", reason, **runtime_fields)
        with self.assertLogs("posthog", level=logging.DEBUG) as logs:
            self._refresh_from(client, source, server)
            self.assertEqual(len(self._warnings(logs, "checkout", reason)), 1)
            for expected_count in (2, 3):
                self._refresh_from(client, source, client_only)
                self._refresh_from(client, source, client_only)
                self.assertEqual(client._warned_unresolvable_flags, {})
                self.assertEqual(
                    len(self._warnings(logs, "checkout", reason)), expected_count - 1
                )
                self._refresh_from(client, source, returning)
                self._refresh_from(client, source, returning)
                self.assertEqual(
                    len(self._warnings(logs, "checkout", reason)), expected_count
                )
                self.assertEqual(client.feature_flags, [returning])
        patch_flags.assert_not_called()

    @parameterized.expand([("api",), ("cache",)])
    @mock.patch("posthog.client.flags")
    def test_client_runtime_preserves_local_value_and_unresolved_reasons(
        self, source, patch_flags
    ):
        client = self._client()
        definitions = [
            _always_on_flag("client-flag", evaluation_runtime="client"),
            self._never_resolvable_flag(
                "continuity", "experience_continuity", evaluation_runtime="client"
            ),
            self._never_resolvable_flag(
                "unsupported", "unsupported_definition", evaluation_runtime="client"
            ),
        ]
        with self.assertNoLogs("posthog", level=logging.WARNING):
            self._refresh_from(client, source, *definitions)
            snapshot = client.evaluate_flags("user-123", only_evaluate_locally=True)

        self.assertEqual(snapshot.keys, ["client-flag"])
        self.assertIs(snapshot.get_flag("client-flag"), True)
        self.assertEqual(
            dict(snapshot.unresolved_flags),
            {
                "continuity": UnresolvedFlagReason.EXPERIENCE_CONTINUITY,
                "unsupported": UnresolvedFlagReason.UNSUPPORTED_DEFINITION,
            },
        )
        self.assertEqual(client.feature_flags, definitions)
        patch_flags.assert_not_called()

    def test_classifies_and_logs_outside_the_publication_lock(self):
        client = self._client()
        lock = client._flag_definition_publication_lock
        lock_held = []
        classify = Client._classify_unresolvable_flags

        def record_lock_and_classify(snapshot):
            lock_held.append(lock._is_owned())
            return classify(snapshot)

        with (
            mock.patch.object(
                Client,
                "_classify_unresolvable_flags",
                side_effect=record_lock_and_classify,
            ),
            mock.patch.object(
                client.log,
                "warning",
                side_effect=lambda *args, **kwargs: lock_held.append(lock._is_owned()),
            ),
        ):
            self._refresh_with(
                client, _always_on_flag("checkout", ensure_experience_continuity=True)
            )

        self.assertEqual(lock_held, [False, False])


class TestEvaluateFlagsFiltering(unittest.TestCase):
    def setUp(self):
        self.client = Client(FAKE_TEST_API_KEY)

    def tearDown(self):
        self.client.shutdown()

    @mock.patch("posthog.client.flags")
    def test_only_accessed_returns_only_accessed_flags(self, patch_flags):
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")
        flags.is_enabled("boolean-flag")
        flags.get_flag("variant-flag")

        accessed = flags.only_accessed()
        self.assertEqual(sorted(accessed.keys), ["boolean-flag", "variant-flag"])

    @mock.patch("posthog.client.flags")
    def test_only_accessed_returns_empty_when_no_flags_accessed(self, patch_flags):
        # The method honors its name: nothing accessed → empty snapshot, no fallback.
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")

        accessed = flags.only_accessed()

        self.assertEqual(accessed.keys, [])

    @mock.patch("posthog.client.flags")
    def test_only_drops_unknown_keys_with_warning(self, patch_flags):
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")

        with self.assertLogs("posthog", level="WARNING") as logs:
            only = flags.only(["boolean-flag", "does-not-exist"])

        self.assertEqual(only.keys, ["boolean-flag"])
        self.assertTrue(any("does-not-exist" in m for m in logs.output))

    @mock.patch("posthog.client.flags")
    def test_filtered_snapshots_do_not_back_propagate_access(self, patch_flags):
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")
        flags.is_enabled("boolean-flag")
        filtered = flags.only_accessed()

        filtered.is_enabled("variant-flag")

        self.assertEqual(flags.only_accessed().keys, ["boolean-flag"])


class TestEvaluateFlagsPerReadEventOption(unittest.TestCase):
    """Per-read ``send_feature_flag_events`` on snapshot reads (sdk-specs
    evaluate-flags "Snapshot feature flag event control")."""

    def setUp(self):
        self.client = Client(FAKE_TEST_API_KEY)

    def tearDown(self):
        self.client.shutdown()

    @staticmethod
    def _flag_called(patch_capture):
        return [
            (c[1]["properties"]["$feature_flag"], c[1]["properties"])
            for c in patch_capture.call_args_list
            if c[0] and c[0][0] == "$feature_flag_called"
        ]

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_option_false_silences_one_read(self, patch_capture, patch_flags):
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")

        enabled = flags.is_enabled("boolean-flag", send_feature_flag_events=False)
        value = flags.get_flag("variant-flag")

        self.assertEqual((enabled, value), (True, "variant-value"))
        self.assertEqual(patch_flags.call_count, 1)
        events = self._flag_called(patch_capture)
        self.assertEqual([key for key, _ in events], ["variant-flag"])
        self.assertEqual(events[0][1]["$feature_flag_response"], "variant-value")
        self.assertEqual(patch_capture.call_args[1]["distinct_id"], "user-1")

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_option_true_sends_events(self, patch_capture, patch_flags):
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")

        flags.is_enabled("boolean-flag", send_feature_flag_events=True)
        flags.get_flag("variant-flag", send_feature_flag_events=True)

        self.assertEqual(
            [key for key, _ in self._flag_called(patch_capture)],
            ["boolean-flag", "variant-flag"],
        )

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_suppressed_read_leaves_dedupe_untouched(self, patch_capture, patch_flags):
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")

        results = [
            flags.is_enabled("boolean-flag", send_feature_flag_events=False),
            flags.get_flag("boolean-flag"),
            flags.is_enabled("boolean-flag"),
        ]

        self.assertEqual(results, [True, True, True])
        self.assertEqual(patch_flags.call_count, 1)
        events = self._flag_called(patch_capture)
        self.assertEqual([key for key, _ in events], ["boolean-flag"])
        self.assertIs(events[0][1]["$feature_flag_response"], True)

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_suppressed_read_leaves_single_flag_getter_exposure_intact(
        self, patch_capture, patch_flags
    ):
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")

        snapshot_value = flags.is_enabled(
            "boolean-flag", send_feature_flag_events=False
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            getter_value = self.client.get_feature_flag("boolean-flag", "user-1")

        self.assertEqual((snapshot_value, getter_value), (True, True))
        events = self._flag_called(patch_capture)
        self.assertEqual([key for key, _ in events], ["boolean-flag"])
        self.assertIs(events[0][1]["$feature_flag_response"], True)

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_suppressed_reads_still_count_for_only_accessed(
        self, patch_capture, patch_flags
    ):
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")

        enabled = flags.is_enabled("boolean-flag", send_feature_flag_events=False)
        value = flags.get_flag("disabled-flag", send_feature_flag_events=False)

        self.assertEqual((enabled, value), (True, False))
        self.assertEqual(
            sorted(flags.only_accessed().keys), ["boolean-flag", "disabled-flag"]
        )
        self.assertEqual(patch_flags.call_count, 1)
        self.assertEqual(self._flag_called(patch_capture), [])

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_suppressed_missing_key_reports_no_missing_flag(
        self, patch_capture, patch_flags
    ):
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")

        enabled = flags.is_enabled("missing-flag", send_feature_flag_events=False)
        value = flags.get_flag("missing-flag", send_feature_flag_events=False)

        self.assertEqual((enabled, value), (False, None))
        self.assertEqual(patch_flags.call_count, 1)
        self.assertEqual(self._flag_called(patch_capture), [])


class TestCaptureWithFlagsSnapshot(unittest.TestCase):
    def setUp(self):
        self.client = Client(FAKE_TEST_API_KEY)

    def tearDown(self):
        self.client.shutdown()

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "_enqueue")
    def test_capture_with_flags_attaches_feature_properties(
        self, patch_enqueue, patch_flags
    ):
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")

        self.client.capture("page_viewed", distinct_id="user-1", flags=flags)

        # Find the page_viewed enqueue (skip $feature_flag_called events from access)
        page_viewed = next(
            (
                call
                for call in patch_enqueue.call_args_list
                if call[0][0]["event"] == "page_viewed"
            ),
            None,
        )
        self.assertIsNotNone(page_viewed)
        properties = page_viewed.kwargs["flag_properties"]
        self.assertEqual(properties["$feature/variant-flag"], "variant-value")
        self.assertEqual(properties["$feature/boolean-flag"], True)
        self.assertEqual(properties["$feature/disabled-flag"], False)
        self.assertEqual(
            sorted(properties["$active_feature_flags"]),
            ["boolean-flag", "variant-flag"],
        )

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "_enqueue")
    def test_capture_with_only_accessed_attaches_only_those_flags(
        self, patch_enqueue, patch_flags
    ):
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")
        flags.is_enabled("boolean-flag")

        self.client.capture(
            "page_viewed", distinct_id="user-1", flags=flags.only_accessed()
        )

        page_viewed = next(
            (
                call
                for call in patch_enqueue.call_args_list
                if call[0][0]["event"] == "page_viewed"
            ),
            None,
        )
        properties = page_viewed.kwargs["flag_properties"]
        self.assertEqual(properties["$feature/boolean-flag"], True)
        self.assertNotIn("$feature/variant-flag", properties)
        self.assertNotIn("$feature/disabled-flag", properties)
        self.assertEqual(properties["$active_feature_flags"], ["boolean-flag"])

    @mock.patch("posthog.client.flags")
    def test_capture_with_flags_does_not_make_extra_flags_request(self, patch_flags):
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")
        calls_before = patch_flags.call_count

        self.client.capture("page_viewed", distinct_id="user-1", flags=flags)

        self.assertEqual(patch_flags.call_count, calls_before)

    @mock.patch("posthog.client.flags")
    def test_capture_exception_forwards_flags_snapshot(self, patch_flags):
        # Auto/manual exception captures should be able to attach a flags snapshot the
        # same way capture() does, so $exception events carry the same flag context.
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")

        with mock.patch.object(self.client, "capture") as inner_capture:
            try:
                raise ValueError("boom")
            except ValueError as exc:
                self.client.capture_exception(exc, distinct_id="user-1", flags=flags)

        self.assertEqual(inner_capture.call_count, 1)
        forwarded = inner_capture.call_args.kwargs.get("flags")
        self.assertIs(forwarded, flags)

    @mock.patch("posthog.client.flags")
    def test_capture_warns_and_uses_flags_when_both_flags_and_send_feature_flags_set(
        self, patch_flags
    ):
        # `flags` always wins regardless of `send_feature_flags`. We log a warning so
        # the precedence isn't surprising when both are provided.
        patch_flags.return_value = _flags_response_fixture()
        flags = self.client.evaluate_flags("user-1")
        calls_before = patch_flags.call_count

        with self.assertLogs("posthog", level="WARNING") as logs:
            self.client.capture(
                "page_viewed",
                distinct_id="user-1",
                flags=flags,
                send_feature_flags=True,
            )

        self.assertEqual(patch_flags.call_count, calls_before)
        self.assertTrue(
            any(
                "Both `flags` and `send_feature_flags` were passed" in m
                for m in logs.output
            )
        )


class TestDeprecationWarnings(unittest.TestCase):
    def setUp(self):
        self.client = Client(FAKE_TEST_API_KEY)

    def tearDown(self):
        self.client.shutdown()

    @parameterized.expand(
        [
            ("feature_enabled", "feature_enabled", ("boolean-flag", "user-1"), {}),
            ("get_feature_flag", "get_feature_flag", ("boolean-flag", "user-1"), {}),
            (
                "get_feature_flag_payload",
                "get_feature_flag_payload",
                ("variant-flag", "user-1"),
                {},
            ),
        ]
    )
    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_legacy_single_flag_methods_emit_deprecation_warning(
        self, _name, method_name, args, kwargs, patch_capture, patch_flags
    ):
        patch_flags.return_value = _flags_response_fixture()

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            getattr(self.client, method_name)(*args, **kwargs)

        deprecation = [
            w
            for w in caught
            if issubclass(w.category, DeprecationWarning)
            and method_name in str(w.message)
        ]
        self.assertEqual(len(deprecation), 1)
        self.assertIn("evaluate_flags", str(deprecation[0].message))

    @mock.patch("posthog.client.flags")
    def test_capture_send_feature_flags_emits_deprecation_warning(self, patch_flags):
        patch_flags.return_value = _flags_response_fixture()

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            self.client.capture(
                "page_viewed", distinct_id="user-1", send_feature_flags=True
            )

        deprecation = [
            w
            for w in caught
            if issubclass(w.category, DeprecationWarning)
            and "send_feature_flags" in str(w.message)
        ]
        self.assertEqual(len(deprecation), 1)
        self.assertIn("evaluate_flags", str(deprecation[0].message))

    @mock.patch("posthog.client.flags")
    @mock.patch.object(Client, "capture")
    def test_feature_enabled_does_not_cascade_deprecation_warnings(
        self, patch_capture, patch_flags
    ):
        # `feature_enabled` calls `_get_feature_flag_result` directly so the user only
        # sees one warning, not three (one each from feature_enabled →
        # get_feature_flag → get_feature_flag_result if it had one).
        patch_flags.return_value = _flags_response_fixture()

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            self.client.feature_enabled("boolean-flag", "user-1")

        deprecation = [w for w in caught if issubclass(w.category, DeprecationWarning)]
        self.assertEqual(len(deprecation), 1)


if __name__ == "__main__":
    unittest.main()
