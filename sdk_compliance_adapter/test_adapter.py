"""Adapter protocol tests, run separately from the SDK's optional-dependency suite."""

import datetime
import importlib.util
import threading
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

import posthog.capture_send
import posthog.client
import posthog.consumer
import posthog.request
from posthog.request import APIError, GetResponse

# The harness protocol exposes the legacy single-flag getters.
pytestmark = pytest.mark.filterwarnings(
    r"ignore:`(get_feature_flag|get_feature_flag_payload)` is deprecated:DeprecationWarning"
)


@pytest.fixture
def adapter(monkeypatch):
    # Importing the adapter installs transport instrumentation. Restore it after
    # every test so collecting these tests alongside SDK tests is safe.
    for module, name in [
        (posthog.capture_send, "_post_v1"),
    ]:
        monkeypatch.setattr(module, name, getattr(module, name))
    spec = importlib.util.spec_from_file_location(
        "compliance_adapter_test", Path(__file__).with_name("adapter.py")
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.app.config["TESTING"] = True
    yield module
    module.state.reset()


def definitions(version=1):
    return {
        "flags": [
            {
                "id": 1,
                "key": "flag",
                "active": True,
                "filters": {
                    "groups": [
                        {
                            "rollout_percentage": 100,
                            "properties": [
                                {
                                    "key": "plan",
                                    "value": False,
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
            }
        ],
        "cohorts": {},
        "group_type_mapping": {},
        "property_matching_version": version,
    }


def initialize(adapter, **overrides):
    config = {
        "api_key": "phc_test_key",
        "host": "http://127.0.0.1:1",
        "personal_api_key": "phx_test_key",
    }
    config.update(overrides)
    response = adapter.app.test_client().post("/init", json=config)
    assert response.status_code == 200
    assert response.json["success"] is True
    return adapter.app.test_client()


@pytest.mark.parametrize(
    "env_value,codec",
    [(None, "gzip"), ("gzip", "gzip"), ("deflate", "deflate"), ("zstd", "zstd")],
)
def test_health_and_init_use_one_codec(adapter, monkeypatch, env_value, codec):
    if env_value is None:
        monkeypatch.delenv("COMPRESSION", raising=False)
    else:
        monkeypatch.setenv("COMPRESSION", env_value)
    capabilities = adapter.app.test_client().get("/health").json["capabilities"]
    assert "feature_flags_local_evaluation_v1" in capabilities
    assert "feature_flags_known_absent_v1" in capabilities
    assert {
        "capture_v1",
        "capture_ai_v1",
        "event_options",
        "event_uuid_override",
        "bounded_retries",
        "disable_geoip",
        "historical_migration",
    } <= set(capabilities)
    assert "flags_response_v4" in capabilities
    assert "feature_flag_payloads" in capabilities
    assert "feature_flags_local_evaluation_v2" in capabilities
    assert "feature_flags_json_group_keys_v1" in capabilities
    assert "feature_flags_definition_polling_v1" in capabilities
    assert "feature_flags_definition_polling_negative_interval_v1" in capabilities
    assert "capture_v0" not in capabilities
    assert "capture_ai_v0" not in capabilities
    assert [c for c in capabilities if c.startswith("encoding_")] == [
        f"encoding_{codec}"
    ]

    initialize(adapter, enable_compression=True)
    assert adapter.state.client.capture_compression.value == codec
    assert adapter.state.client.capture_ai_compression.value == codec


@pytest.mark.parametrize(
    "route,method", [("/capture", "capture"), ("/capture_ai", "capture_ai")]
)
def test_capture_passes_options_and_uuid_unchanged(adapter, monkeypatch, route, method):
    client = initialize(adapter, personal_api_key=None)
    sent = Mock(return_value="0190a5a8-0000-7000-8000-000000000001")
    monkeypatch.setattr(adapter.state.client, method, sent)
    options = {"cookieless_mode": "no", "process_person_profile": 0.0, "custom": [1]}

    response = client.post(
        route,
        json={
            "distinct_id": "user",
            "event": "$ai_generation",
            "properties": {"$ignore_sent_at": "maybe"},
            "options": options,
            "uuid": "0190A5A8-0000-7000-8000-000000000001",
        },
    )

    assert response.json == {
        "success": True,
        "uuid": "0190a5a8-0000-7000-8000-000000000001",
    }
    sent.assert_called_once_with(
        "$ai_generation",
        distinct_id="user",
        properties={"$ignore_sent_at": "maybe"},
        options=options,
        uuid="0190A5A8-0000-7000-8000-000000000001",
    )


def test_init_enables_explicit_definitions_loading_without_polling(adapter):
    initialize(adapter)
    assert adapter.state.client.personal_api_key == "phx_test_key"
    assert adapter.state.client.enable_local_evaluation is True
    assert adapter.state.client.poll_interval == 0
    assert adapter.state.client.poller is None
    assert adapter.state.remote_client.enable_local_evaluation is False
    assert adapter.state.remote_client.personal_api_key is None


@pytest.mark.parametrize(
    "polling_options,expected_poll_interval,expects_poller",
    [
        ({"feature_flags_polling_default": True}, 30, True),
        ({"feature_flags_polling_interval_ms": 1000}, 5, True),
        ({"feature_flags_polling_interval_ms": -1000}, 5, True),
        ({"feature_flags_polling_interval_ms": 0}, 0, False),
    ],
)
def test_init_polling_options_load_definitions_and_schedule_polling(
    adapter, monkeypatch, polling_options, expected_poll_interval, expects_poller
):
    get = Mock(return_value=GetResponse(data=definitions()))
    monkeypatch.setattr(posthog.client, "get", get)
    poller = Mock()
    monkeypatch.setattr(posthog.client, "Poller", poller)

    initialize(adapter, **polling_options)

    client = adapter.state.client
    assert client.poll_interval == expected_poll_interval
    get.assert_called_once()
    assert client.feature_flags_by_key is not None
    assert "flag" in client.feature_flags_by_key
    if expects_poller:
        poller.assert_called_once()
        assert poller.call_args.kwargs["interval"] == datetime.timedelta(
            seconds=expected_poll_interval
        )
        assert client.poller is poller.return_value
        poller.return_value.start.assert_called_once()
    else:
        poller.assert_not_called()
        assert client.poller is None


def test_remote_only_init_does_not_require_a_privileged_key(adapter):
    initialize(adapter, personal_api_key=None)
    assert adapter.state.client.personal_api_key is None
    assert adapter.state.remote_client is None


@pytest.mark.parametrize("version,expected", [(1, True), (2, False)])
def test_reload_and_conclusive_local_result(adapter, monkeypatch, version, expected):
    client = initialize(adapter)
    get = Mock(return_value=GetResponse(data=definitions(version)))
    monkeypatch.setattr(posthog.client, "get", get)
    remote = Mock(side_effect=AssertionError("Local-only must never request /flags"))
    monkeypatch.setattr(adapter.state.client, "_get_flags_decision", remote)
    assert client.post("/reload_feature_flag_definitions", json={}).json == {
        "success": True,
        "ready": True,
    }
    response = client.post(
        "/get_feature_flag",
        json={
            "key": "flag",
            "distinct_id": "user",
            "person_properties": {"plan": "banana"},
            "only_evaluate_locally": True,
        },
    )
    assert response.json == {
        "success": True,
        "value": expected,
        "locally_evaluated": True,
    }
    get.assert_called_once()
    assert get.call_args.args[0] == "phx_test_key"
    assert get.call_args.args[1].startswith("/flags/definitions?token=phc_test_key")
    assert adapter.state.client.poller is None
    remote.assert_not_called()


def test_inconclusive_local_result_is_not_reported_as_false(adapter, monkeypatch):
    client = initialize(adapter)
    monkeypatch.setattr(
        posthog.client, "get", Mock(return_value=GetResponse(data=definitions()))
    )
    client.post("/reload_feature_flag_definitions", json={})
    remote = Mock(side_effect=AssertionError("Unexpected /flags fallback"))
    monkeypatch.setattr(adapter.state.client, "_get_flags_decision", remote)
    response = client.post(
        "/get_feature_flag",
        json={"key": "flag", "distinct_id": "user", "only_evaluate_locally": True},
    )
    assert response.json["success"] is False
    assert response.json["value"] is None
    assert response.json["locally_evaluated"] is False
    remote.assert_not_called()


def test_force_remote_bypasses_loaded_local_definitions(adapter, monkeypatch):
    client = initialize(adapter)
    monkeypatch.setattr(
        posthog.client, "get", Mock(return_value=GetResponse(data=definitions()))
    )
    client.post("/reload_feature_flag_definitions", json={})
    remote = Mock(
        return_value=posthog.client.normalize_flags_response(
            {"featureFlags": {"flag": False}}
        )
    )
    monkeypatch.setattr(adapter.state.remote_client, "_get_flags_decision", remote)
    monkeypatch.setattr(adapter.state.remote_client, "capture", Mock())
    response = client.post(
        "/get_feature_flag",
        json={
            "key": "flag",
            "distinct_id": "user",
            "person_properties": {"plan": "banana"},
            "force_remote": True,
        },
    )
    assert response.json == {"success": True, "value": False}
    remote.assert_called_once()


def test_payload_route_reads_remotely_and_returns_the_parsed_payload(
    adapter, monkeypatch
):
    client = initialize(adapter)
    remote = Mock(
        return_value=posthog.client.normalize_flags_response(
            {
                "featureFlags": {"flag": True},
                "featureFlagPayloads": {"flag": '{"columns": 2}'},
            }
        )
    )
    monkeypatch.setattr(adapter.state.remote_client, "_get_flags_decision", remote)
    response = client.post(
        "/get_feature_flag_payload", json={"key": "flag", "distinct_id": "user"}
    )
    assert response.json == {"success": True, "value": {"columns": 2}}
    remote.assert_called_once()
    assert (
        client.post("/get_feature_flag_payload", json={"key": "flag"}).status_code
        == 400
    )


def test_payload_route_honors_local_only_evaluation(adapter, monkeypatch):
    client = initialize(adapter)
    local = definitions()
    local["flags"][0]["filters"]["payloads"] = {"true": '{"columns": 2}'}
    monkeypatch.setattr(
        posthog.client, "get", Mock(return_value=GetResponse(data=local))
    )
    client.post("/reload_feature_flag_definitions", json={})
    remote = Mock(side_effect=AssertionError("Local-only must never request /flags"))
    monkeypatch.setattr(adapter.state.client, "_get_flags_decision", remote)
    monkeypatch.setattr(adapter.state.remote_client, "_get_flags_decision", remote)
    response = client.post(
        "/get_feature_flag_payload",
        json={
            "key": "flag",
            "distinct_id": "user",
            "person_properties": {"plan": "banana"},
            "only_evaluate_locally": True,
        },
    )
    assert response.json == {"success": True, "value": {"columns": 2}}
    remote.assert_not_called()


@pytest.mark.parametrize("route", ["/get_feature_flag", "/get_feature_flag_payload"])
def test_rejects_conflicting_evaluation_modes(adapter, route):
    client = initialize(adapter)
    response = client.post(
        route,
        json={
            "key": "flag",
            "distinct_id": "user",
            "only_evaluate_locally": True,
            "force_remote": True,
        },
    )
    assert response.status_code == 400


def test_known_absent_keys_resolve_locally(adapter, monkeypatch):
    client = initialize(adapter)
    monkeypatch.setattr(
        posthog.client, "get", Mock(return_value=GetResponse(data=definitions()))
    )
    client.post("/reload_feature_flag_definitions", json={})
    remote = Mock(side_effect=AssertionError("Local-only must never request /flags"))
    monkeypatch.setattr(adapter.state.client, "_get_flags_decision", remote)
    response = client.post(
        "/get_feature_flag",
        json={
            "key": "flag",
            "distinct_id": "user",
            "person_properties": {"plan": "banana"},
            "person_property_keys_known_absent": ["plan"],
            "only_evaluate_locally": True,
        },
    )
    assert response.json == {
        "success": True,
        "value": False,
        "locally_evaluated": True,
    }
    remote.assert_not_called()


def test_allow_remote_fallback_sends_known_absent_keys(adapter, monkeypatch):
    client = initialize(adapter)
    monkeypatch.setattr(
        posthog.client, "get", Mock(return_value=GetResponse(data=definitions()))
    )
    client.post("/reload_feature_flag_definitions", json={})
    remote = Mock(
        return_value=posthog.client.normalize_flags_response(
            {"featureFlags": {"flag": True}}
        )
    )
    monkeypatch.setattr(adapter.state.client, "_get_flags_decision", remote)
    monkeypatch.setattr(
        adapter.state.remote_client,
        "_get_flags_decision",
        Mock(side_effect=AssertionError("Fallback must use the local client")),
    )
    monkeypatch.setattr(adapter.state.client, "capture", Mock())
    response = client.post(
        "/get_feature_flag",
        json={
            "key": "flag",
            "distinct_id": "user",
            "person_property_keys_known_absent": ["region"],
            "group_property_keys_known_absent": {"organization": ["tier"]},
            "allow_remote_fallback": True,
        },
    )
    assert response.json == {"success": True, "value": True}
    remote.assert_called_once()
    assert remote.call_args.kwargs["person_property_keys_known_absent"] == ["region"]
    assert remote.call_args.kwargs["group_property_keys_known_absent"] == {
        "organization": ["tier"]
    }


def test_over_limit_known_absent_keys_are_rejected_by_the_sdk(adapter, monkeypatch):
    client = initialize(adapter)
    remote = Mock(side_effect=AssertionError("Over-limit lists must not be sent"))
    monkeypatch.setattr(adapter.state.client, "_get_flags_decision", remote)
    response = client.post(
        "/get_feature_flag",
        json={
            "key": "flag",
            "distinct_id": "user",
            "person_property_keys_known_absent": ["plan"] * 1001,
            "allow_remote_fallback": True,
        },
    )
    assert response.status_code == 500
    assert "at most 1000" in response.json["error"]
    remote.assert_not_called()


@pytest.mark.parametrize(
    "mode", [{"force_remote": True}, {"only_evaluate_locally": True}]
)
def test_allow_remote_fallback_conflicts_with_other_modes(adapter, mode):
    client = initialize(adapter)
    response = client.post(
        "/get_feature_flag",
        json={
            "key": "flag",
            "distinct_id": "user",
            "allow_remote_fallback": True,
            **mode,
        },
    )
    assert response.status_code == 400


@pytest.mark.parametrize("properties,local", [({"plan": "banana"}, True), ({}, False)])
def test_remote_fallback_uses_the_default_getter_on_the_local_client(
    adapter, monkeypatch, properties, local
):
    # A conclusive local result needs no request; an inconclusive one asks /flags
    # from the client that holds the definitions, and the read sends its event.
    client = initialize(adapter)
    monkeypatch.setattr(
        posthog.client, "get", Mock(return_value=GetResponse(data=definitions()))
    )
    client.post("/reload_feature_flag_definitions", json={})
    remote = Mock(
        return_value=posthog.client.normalize_flags_response(
            {"featureFlags": {"flag": "remote-value"}}
        )
    )
    monkeypatch.setattr(adapter.state.client, "_get_flags_decision", remote)
    unused = Mock(side_effect=AssertionError("The remote-only client is not used"))
    monkeypatch.setattr(adapter.state.remote_client, "_get_flags_decision", unused)
    captured = Mock()
    monkeypatch.setattr(adapter.state.client, "capture", captured)
    response = client.post(
        "/get_feature_flag",
        json={
            "key": "flag",
            "distinct_id": "user",
            "person_properties": properties,
            "allow_remote_fallback": True,
        },
    )
    assert response.json == {
        "success": True,
        "value": True if local else "remote-value",
    }
    assert remote.call_count == (0 if local else 1)
    [call] = captured.call_args_list
    assert call.args[0] == "$feature_flag_called"
    assert call.kwargs["properties"]["locally_evaluated"] is local


@pytest.mark.parametrize("timeout", [0, -1, 30001, True, "100", None])
def test_reload_validates_deadline(adapter, timeout):
    client = initialize(adapter)
    assert (
        client.post(
            "/reload_feature_flag_definitions", json={"timeout_ms": timeout}
        ).status_code
        == 400
    )


def test_reload_requires_client_and_privileged_key(adapter):
    client = adapter.app.test_client()
    assert client.post("/reload_feature_flag_definitions", json={}).status_code == 400
    initialize(adapter, personal_api_key=None)
    assert client.post("/reload_feature_flag_definitions", json={}).status_code == 400


@pytest.mark.parametrize("status", [401, 402, 500])
def test_failed_reload_does_not_report_previous_snapshot_ready(
    adapter, monkeypatch, status
):
    client = initialize(adapter)
    get = Mock(return_value=GetResponse(data=definitions()))
    monkeypatch.setattr(posthog.client, "get", get)
    assert (
        client.post("/reload_feature_flag_definitions", json={}).json["ready"] is True
    )
    get.side_effect = APIError(status, "definitions unavailable")
    response = client.post("/reload_feature_flag_definitions", json={})
    assert response.status_code == 502
    assert response.json["ready"] is False
    assert response.json["success"] is False
    assert get.call_count == 2


def test_reload_is_bounded_and_does_not_overlap_requests(adapter, monkeypatch):
    client = initialize(adapter)
    release = threading.Event()
    get = Mock(
        side_effect=lambda *args, **kwargs: (
            release.wait(2),
            GetResponse(data=definitions()),
        )[1]
    )
    monkeypatch.setattr(posthog.client, "get", get)
    try:
        start = time.monotonic()
        response = client.post(
            "/reload_feature_flag_definitions", json={"timeout_ms": 10}
        )
        assert response.status_code == 504
        assert response.json["ready"] is False
        assert time.monotonic() - start < 1
        assert (
            client.post("/reload_feature_flag_definitions", json={}).status_code == 409
        )
        get.assert_called_once()
    finally:
        release.set()
        thread = getattr(adapter.state, "reload_thread", None)
        if thread:
            thread.join(timeout=3)


def test_reset_disposes_both_clients_and_clears_reload_state(adapter, monkeypatch):
    client = initialize(adapter)
    local = adapter.state.client
    remote = adapter.state.remote_client
    local_shutdown = Mock(wraps=local.shutdown)
    remote_shutdown = Mock(wraps=remote.shutdown)
    monkeypatch.setattr(local, "shutdown", local_shutdown)
    monkeypatch.setattr(remote, "shutdown", remote_shutdown)
    assert client.post("/reset").json == {"success": True}
    local_shutdown.assert_called_once()
    remote_shutdown.assert_called_once()
    assert adapter.state.client is None
    assert adapter.state.remote_client is None
    assert adapter.state.reload_thread is None


def test_reload_refreshes_even_when_definitions_are_empty(adapter, monkeypatch):
    client = initialize(adapter)
    empty = definitions()
    empty["flags"] = []
    get = Mock(return_value=GetResponse(data=empty))
    monkeypatch.setattr(posthog.client, "get", get)
    for _ in range(2):
        assert client.post("/reload_feature_flag_definitions", json={}).json == {
            "success": True,
            "ready": True,
        }
    assert get.call_count == 2


def test_timed_out_reload_cannot_publish_into_replacement_client(adapter, monkeypatch):
    client = initialize(adapter)
    old_client = adapter.state.client
    release = threading.Event()
    monkeypatch.setattr(
        posthog.client,
        "get",
        Mock(
            side_effect=lambda *args, **kwargs: (
                release.wait(2),
                GetResponse(data=definitions(2)),
            )[1]
        ),
    )
    thread = None
    try:
        assert (
            client.post(
                "/reload_feature_flag_definitions", json={"timeout_ms": 10}
            ).status_code
            == 504
        )
        thread = adapter.state.reload_thread
        initialize(adapter)
        new_client = adapter.state.client
        release.set()
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert old_client.feature_flags is not None
        assert new_client is not old_client
        assert new_client.feature_flags is None
        assert new_client.poller is None
    finally:
        release.set()
        if thread:
            thread.join(timeout=3)
