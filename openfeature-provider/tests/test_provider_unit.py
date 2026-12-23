from unittest.mock import MagicMock, patch

import pytest
from openfeature.evaluation_context import EvaluationContext
from openfeature.exception import (
    FlagNotFoundError,
    TargetingKeyMissingError,
    TypeMismatchError,
)
from openfeature.flag_evaluation import Reason

from openfeature.contrib.provider.posthog import PostHogProvider
from posthog import Posthog, WorkloadIdentity

from tests.conftest import make_result


def _provider(fake_client, **kwargs):
    return PostHogProvider(fake_client, default_distinct_id="anon", **kwargs)


def test_metadata(fake_client):
    assert _provider(fake_client).get_metadata().name == "PostHogProvider"


@pytest.mark.parametrize(
    ("enabled", "reason", "expected_value", "expected_reason"),
    [
        (True, "matched condition set 1", True, Reason.TARGETING_MATCH),
        # Active flag, user matched nothing -> DEFAULT (not DISABLED).
        (False, "no condition set matched", False, Reason.DEFAULT),
        # Only an explicitly-disabled flag maps to DISABLED.
        (False, "flag is disabled", False, Reason.DISABLED),
    ],
)
def test_boolean_reason_mapping(
    fake_client, enabled, reason, expected_value, expected_reason
):
    fake_client.get_feature_flag_result.return_value = make_result(
        enabled=enabled, variant=None, reason=reason
    )
    details = _provider(fake_client).resolve_boolean_details(
        "flag", not expected_value, EvaluationContext("user-1")
    )
    assert details.value is expected_value
    assert details.reason == expected_reason
    assert details.flag_metadata["posthog_reason"] == reason
    fake_client.get_feature_flag_result.assert_called_once()


def test_string_variant(fake_client):
    fake_client.get_feature_flag_result.return_value = make_result(
        enabled=True, variant="control"
    )
    details = _provider(fake_client).resolve_string_details(
        "exp", "x", EvaluationContext("user-1")
    )
    assert details.value == "control"
    assert details.variant == "control"


def test_string_on_boolean_flag_is_type_mismatch(fake_client):
    fake_client.get_feature_flag_result.return_value = make_result(
        enabled=True, variant=None
    )
    with pytest.raises(TypeMismatchError):
        _provider(fake_client).resolve_string_details(
            "flag", "x", EvaluationContext("user-1")
        )


@pytest.mark.parametrize(
    ("resolver", "variant", "expected"),
    [
        ("resolve_integer_details", "42", 42),
        ("resolve_integer_details", "3", 3),
        ("resolve_float_details", "3.5", 3.5),
        ("resolve_float_details", "3", 3.0),
        ("resolve_integer_details", 42, 42),
        ("resolve_integer_details", 3.5, 3),
        ("resolve_float_details", 42, 42.0),
        ("resolve_float_details", 3.5, 3.5),
    ],
)
def test_number_variant_parse(fake_client, resolver, variant, expected):
    fake_client.get_feature_flag_result.return_value = make_result(
        enabled=True, variant=variant
    )
    details = getattr(_provider(fake_client), resolver)("n", 0, EvaluationContext("u"))
    assert details.value == expected


@pytest.mark.parametrize(
    ("resolver", "variant"),
    [
        ("resolve_integer_details", "not-an-int"),
        ("resolve_integer_details", None),
        ("resolve_float_details", "abc"),
        ("resolve_float_details", None),
    ],
)
def test_number_variant_parse_failure(fake_client, resolver, variant):
    fake_client.get_feature_flag_result.return_value = make_result(
        enabled=True, variant=variant
    )
    with pytest.raises(TypeMismatchError):
        getattr(_provider(fake_client), resolver)("n", 0, EvaluationContext("u"))


@pytest.mark.parametrize(
    "resolver", ["resolve_integer_details", "resolve_float_details"]
)
@pytest.mark.parametrize(
    ("variant", "expected"),
    [("0x10", 16), ("0Xff", 255), (" 0xA0 ", 160), ("0x0", 0), ("042", 42)],
)
def test_hex_number_variant(fake_client, resolver, variant, expected):
    fake_client.get_feature_flag_result.return_value = make_result(variant=variant)
    details = getattr(_provider(fake_client), resolver)("n", 0, EvaluationContext("u"))
    assert details.value == expected
    assert type(details.value) is (
        int if resolver == "resolve_integer_details" else float
    )
    assert details.variant == variant


@pytest.mark.parametrize(
    "resolver", ["resolve_integer_details", "resolve_float_details"]
)
@pytest.mark.parametrize(
    "variant", ["0x", "0xgg", "0x1.5", "0x_10", "0x1_0", "-0x10", "+0x10"]
)
def test_invalid_hex_number_variant(fake_client, resolver, variant):
    fake_client.get_feature_flag_result.return_value = make_result(variant=variant)
    with pytest.raises(TypeMismatchError):
        getattr(_provider(fake_client), resolver)("n", 0, EvaluationContext("u"))


def test_hex_integer_beyond_decimal_string_limit(fake_client):
    variant = "0x" + "f" * 4000
    fake_client.get_feature_flag_result.return_value = make_result(variant=variant)
    details = _provider(fake_client).resolve_integer_details(
        "n", 0, EvaluationContext("u")
    )
    assert details.value == (1 << 16000) - 1
    assert details.variant == variant


def test_large_representable_hex_float(fake_client):
    variant = "0x" + "f" * 255
    fake_client.get_feature_flag_result.return_value = make_result(variant=variant)
    details = _provider(fake_client).resolve_float_details(
        "n", 0.0, EvaluationContext("u")
    )
    assert details.value == float(int(variant, 16))
    assert isinstance(details.value, float)


def test_hex_float_overflow_is_type_mismatch(fake_client):
    fake_client.get_feature_flag_result.return_value = make_result(
        variant="0x" + "f" * 4000
    )
    with pytest.raises(TypeMismatchError):
        _provider(fake_client).resolve_float_details("n", 0.0, EvaluationContext("u"))


def test_object_payload(fake_client):
    fake_client.get_feature_flag_result.return_value = make_result(
        enabled=True, variant="v1", payload={"color": "blue"}
    )
    details = _provider(fake_client).resolve_object_details(
        "cfg", {}, EvaluationContext("u")
    )
    assert details.value == {"color": "blue"}


def test_object_payload_list(fake_client):
    fake_client.get_feature_flag_result.return_value = make_result(
        enabled=True, variant="v1", payload=[1, 2, 3]
    )
    details = _provider(fake_client).resolve_object_details(
        "cfg", {}, EvaluationContext("u")
    )
    assert details.value == [1, 2, 3]


def test_object_missing_payload_is_type_mismatch(fake_client):
    fake_client.get_feature_flag_result.return_value = make_result(
        enabled=True, variant="v1", payload=None
    )
    with pytest.raises(TypeMismatchError):
        _provider(fake_client).resolve_object_details("cfg", {}, EvaluationContext("u"))


# A user who matches no condition / a disabled flag (enabled=False, variant/payload
# absent) is NOT a type error: the default is returned with a normal reason and no
# error_code, instead of TYPE_MISMATCH / Reason.ERROR.
def test_string_unmatched_returns_default_without_error(fake_client):
    fake_client.get_feature_flag_result.return_value = make_result(
        enabled=False, variant=None, reason="no condition set matched"
    )
    details = _provider(fake_client).resolve_string_details(
        "exp", "fallback", EvaluationContext("user-1")
    )
    assert details.value == "fallback"
    assert details.reason == Reason.DEFAULT
    assert details.error_code is None


@pytest.mark.parametrize(
    "resolver", ["resolve_integer_details", "resolve_float_details"]
)
def test_number_unmatched_returns_default_without_error(fake_client, resolver):
    fake_client.get_feature_flag_result.return_value = make_result(
        enabled=False, variant=None, reason="no condition set matched"
    )
    details = getattr(_provider(fake_client), resolver)("n", 7, EvaluationContext("u"))
    assert details.value == 7
    assert details.reason == Reason.DEFAULT
    assert details.error_code is None


def test_object_unmatched_returns_default_without_error(fake_client):
    fake_client.get_feature_flag_result.return_value = make_result(
        enabled=False, variant=None, payload=None, reason="no condition set matched"
    )
    default = {"fallback": True}
    details = _provider(fake_client).resolve_object_details(
        "cfg", default, EvaluationContext("u")
    )
    assert details.value == default
    assert details.reason == Reason.DEFAULT
    assert details.error_code is None


def test_flag_not_found_raises(fake_client):
    fake_client.get_feature_flag_result.return_value = None
    with pytest.raises(FlagNotFoundError):
        _provider(fake_client).resolve_boolean_details(
            "missing", False, EvaluationContext("u")
        )


def test_missing_targeting_key_no_default(fake_client):
    provider = PostHogProvider(fake_client)  # no default_distinct_id
    with pytest.raises(TargetingKeyMissingError):
        provider.resolve_boolean_details("flag", False, EvaluationContext())


def test_default_distinct_id_used_when_no_targeting_key(fake_client):
    fake_client.get_feature_flag_result.return_value = make_result()
    _provider(fake_client).resolve_boolean_details("flag", False, EvaluationContext())
    args, _ = fake_client.get_feature_flag_result.call_args
    assert args[1] == "anon"


def test_context_split(fake_client):
    fake_client.get_feature_flag_result.return_value = make_result()
    ctx = EvaluationContext(
        "u",
        {
            "plan": "pro",
            "groups": {"org": "acme"},
            "group_properties": {"org": {"tier": "ent"}},
        },
    )
    _provider(fake_client).resolve_boolean_details("flag", False, ctx)
    kwargs = fake_client.get_feature_flag_result.call_args.kwargs
    assert kwargs["groups"] == {"org": "acme"}
    assert kwargs["group_properties"] == {"org": {"tier": "ent"}}
    assert kwargs["person_properties"] == {"plan": "pro"}


@pytest.mark.parametrize("bad_value", ["acme", ["a", "b"], 42])
def test_context_split_non_dict_groups_coerced_to_none(fake_client, bad_value):
    # A non-dict `groups` / `group_properties` is coerced to {} and forwarded as
    # None, never passed straight through to get_feature_flag_result.
    fake_client.get_feature_flag_result.return_value = make_result()
    ctx = EvaluationContext("u", {"groups": bad_value, "group_properties": bad_value})
    _provider(fake_client).resolve_boolean_details("flag", False, ctx)
    kwargs = fake_client.get_feature_flag_result.call_args.kwargs
    assert kwargs["groups"] is None
    assert kwargs["group_properties"] is None


def test_send_feature_flag_events_forwarded(fake_client):
    fake_client.get_feature_flag_result.return_value = make_result()
    _provider(fake_client, send_feature_flag_events=False).resolve_boolean_details(
        "flag", False, EvaluationContext("u")
    )
    assert (
        fake_client.get_feature_flag_result.call_args.kwargs["send_feature_flag_events"]
        is False
    )


def test_initialize_skips_preload_without_local_evaluation_auth(fake_client):
    # fake_client has neither secret_key nor workload_identity by default.
    PostHogProvider(fake_client).initialize(EvaluationContext())
    fake_client.load_feature_flags.assert_not_called()


def test_initialize_preloads_with_workload_identity():
    # A real client, so the attribute the provider reads has to exist on it.
    client = Posthog(
        "phc_test",
        send=False,
        sync_mode=True,
        workload_identity=WorkloadIdentity(
            project_id=1, subject_token=lambda audience: "subject-token"
        ),
    )
    with patch.object(client, "load_feature_flags") as load:
        PostHogProvider(client).initialize(EvaluationContext())
    client.shutdown()
    load.assert_called_once_with()


def test_initialize_preloads_with_a_client_that_predates_workload_identity():
    client = MagicMock(spec=["secret_key", "load_feature_flags"])
    client.secret_key = "phs_test"
    PostHogProvider(client).initialize(EvaluationContext())
    client.load_feature_flags.assert_called_once_with()

    client.load_feature_flags.reset_mock()
    client.secret_key = None
    PostHogProvider(client).initialize(EvaluationContext())
    client.load_feature_flags.assert_not_called()


def test_initialize_logs_warning_on_preload_failure(fake_client, caplog):
    fake_client.secret_key = "phx_test"
    fake_client.load_feature_flags.side_effect = RuntimeError("bad key")
    with caplog.at_level("WARNING"):
        PostHogProvider(fake_client).initialize(EvaluationContext())
    fake_client.load_feature_flags.assert_called_once()
    assert "failed to preload" in caplog.text


def test_shutdown_does_not_touch_client(fake_client):
    PostHogProvider(fake_client).shutdown()
    fake_client.shutdown.assert_not_called()
