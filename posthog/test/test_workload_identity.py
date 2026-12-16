"""Workload identity: local-evaluation flag definitions with an exchanged workload token.

The token endpoint (``_post_token_exchange``) and the definitions request
(``posthog.client.get``) are faked, and the token source reads a fake clock, so
no test touches the network or sleeps. Hosts, tokens and project IDs are invented.
"""

import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Union
from unittest import mock

import pytest
import requests

import posthog.workload_identity as wi
from posthog.client import Client
from posthog.flag_definition_cache import FlagDefinitionCacheProvider
from posthog.request import APIError, GetResponse
from posthog.workload_identity import (
    WorkloadExchangeEvent,
    WorkloadIdentity,
    WorkloadIdentityError,
    file_subject_token,
    gcp_subject_token,
)

PROJECT_TOKEN = "test-token"
START = datetime(2025, 1, 1, tzinfo=timezone.utc)
DEFINITIONS = {
    "flags": [
        {
            "id": 1,
            "key": "beta-ui",
            "active": True,
            "filters": {"groups": [{"properties": [], "rollout_percentage": 100}]},
        }
    ],
    "group_type_mapping": {},
    "cohorts": {},
}


class FakeClock:
    def __init__(self) -> None:
        self.t = START.timestamp()

    def now(self) -> float:
        return self.t

    def advance(self, **delta: float) -> None:
        self.t += timedelta(**delta).total_seconds()


def issue(token: str, expires_in: Any = 3600) -> wi._ExchangeResponse:
    body = {
        "access_token": token,
        "issued_token_type": "urn:ietf:params:oauth:token-type:access_token",
        "token_type": "Bearer",
        "expires_in": expires_in,
    }
    return wi._ExchangeResponse(200, None, json.dumps(body).encode())


def refuse(
    status: int,
    body: Optional[Dict[str, Any]] = None,
    retry_after: Optional[str] = None,
) -> wi._ExchangeResponse:
    return wi._ExchangeResponse(status, retry_after, json.dumps(body or {}).encode())


Response = Union[wi._ExchangeResponse, Exception]


class TokenEndpoint:
    """Fakes ``POST {exchange host}/oauth/token``. By default the nth exchange
    issues ``workload-token-n`` for an hour."""

    def __init__(self, journal: List[str], clock: FakeClock) -> None:
        self.journal = journal
        self.clock = clock
        self.requests: List[Dict[str, Any]] = []
        self.next: List[Response] = []
        self.every: Optional[Callable[[int], Response]] = None
        self.during: Optional[Callable[[], None]] = None

    def __call__(self, url: str, form: Dict[str, str], timeout: float):
        self.requests.append(
            {"url": url, "form": dict(form), "timeout": timeout, "at": self.clock.now()}
        )
        self.journal.append("exchange")
        if self.during is not None:
            self.during()
        n = len(self.requests)
        if self.next:
            response = self.next.pop(0)
        elif self.every is not None:
            response = self.every(n)
        else:
            response = issue(f"workload-token-{n}")
        if isinstance(response, Exception):
            raise response
        return response

    @property
    def subject_tokens(self) -> List[str]:
        return [r["form"]["subject_token"] for r in self.requests]


class DefinitionsEndpoint:
    """Fakes the definitions request; records the bearer credential of each call."""

    def __init__(self, journal: List[str]) -> None:
        self.journal = journal
        self.calls: List[Dict[str, Any]] = []
        self.next: List[Union[GetResponse, Exception]] = []
        self.every: Optional[Union[GetResponse, Exception]] = None

    def __call__(self, api_key, url, host=None, timeout=None, etag=None):
        self.calls.append(
            {"auth": f"Bearer {api_key}", "url": url, "host": host, "timeout": timeout}
        )
        self.journal.append("definitions")
        if self.next:
            response = self.next.pop(0)
        elif self.every is not None:
            response = self.every
        else:
            response = GetResponse(data=DEFINITIONS)
        if isinstance(response, Exception):
            raise response
        return response

    @property
    def auths(self) -> List[str]:
        return [c["auth"] for c in self.calls]


def unauthorized() -> APIError:
    return APIError(401, "Invalid token")


class StaticSource:
    def __init__(self, *tokens: str) -> None:
        self.tokens = list(tokens) or ["subject-token-1"]
        self.audiences: List[str] = []

    def __call__(self, audience: str) -> str:
        self.audiences.append(audience)
        return self.tokens[min(len(self.audiences), len(self.tokens)) - 1]


class Harness:
    def __init__(self) -> None:
        self.journal: List[str] = []
        self.clock = FakeClock()
        self.tokens = TokenEndpoint(self.journal, self.clock)
        self.definitions = DefinitionsEndpoint(self.journal)
        self.events: List[WorkloadExchangeEvent] = []

    def client(
        self,
        *,
        source: Optional[Callable[[str], Any]] = None,
        random: float = 0.0,
        project_id: Any = 12345,
        exchange_host: Optional[str] = None,
        on_exchange: Optional[Callable[[WorkloadExchangeEvent], None]] = None,
        **kwargs: Any,
    ) -> Client:
        kwargs.setdefault("host", "https://us.i.posthog.com")
        client = Client(
            PROJECT_TOKEN,
            sync_mode=True,
            send=False,
            workload_identity=WorkloadIdentity(
                project_id=project_id,
                subject_token=source or StaticSource(),
                exchange_host=exchange_host,
                on_exchange=on_exchange or self.events.append,
            ),
            **kwargs,
        )
        token_source = client._workload_tokens
        assert token_source is not None
        token_source._clock = self.clock.now
        token_source._random = lambda: random
        return client


@pytest.fixture
def harness():
    h = Harness()
    with (
        mock.patch.object(wi, "_post_token_exchange", h.tokens),
        mock.patch("posthog.client.get", h.definitions),
    ):
        yield h


def evaluates_locally(client: Client) -> bool:
    with mock.patch("posthog.client.flags") as remote:
        flags = client.evaluate_flags("user-123", flag_keys=["beta-ui"])
    return flags.get_flag("beta-ui") is True and not remote.called


def failures(events: List[WorkloadExchangeEvent]) -> List[WorkloadIdentityError]:
    return [e.error for e in events if e.error is not None]


def utc(minutes: float = 0, seconds: float = 0) -> datetime:
    return START + timedelta(minutes=minutes, seconds=seconds)


# Configuration


@pytest.mark.parametrize(
    "kwargs, setting",
    [
        pytest.param(
            {"personal_api_key": "phx_test_personal_key"},
            "personal_api_key",
            marks=pytest.mark.filterwarnings("ignore::DeprecationWarning"),
        ),
        ({"secret_key": "phs_test_secret_key"}, "secret_key"),
        ({"identity": {"project_id": 0}}, "project_id"),
        ({"identity": {"project_id": -1}}, "project_id"),
        ({"identity": {"project_id": "12a"}}, "project_id"),
        ({"identity": {"project_id": True}}, "project_id"),
        ({"identity": {"subject_token": None}}, "subject_token"),
        ({"host": "https://proxy.example.com"}, "exchange_host"),
        ({"host": "us.i.posthog.com"}, "exchange_host"),
        ({"host": "https://us.i.posthog.com/ingest"}, "exchange_host"),
        (
            {"identity": {"exchange_host": "http://posthog.example.com"}},
            "exchange_host",
        ),
        (
            {"identity": {"exchange_host": "https://posthog.example.com/app"}},
            "exchange_host",
        ),
        ({"identity": {"exchange_host": "https://us.i.posthog.com?"}}, "exchange_host"),
        ({"identity": {"exchange_host": "https://us.i.posthog.com#"}}, "exchange_host"),
        ({"identity": {"exchange_host": "posthog.example.com"}}, "exchange_host"),
        (
            {"identity": {"exchange_host": "https://user:pass@us.i.posthog.com?x=1#y"}},
            "exchange_host",
        ),
        ({"app_host": "https://user:pass@us.posthog.com"}, "app_host"),
        ({"app_host": "http://posthog.example.com"}, "app_host"),
    ],
)
def test_an_invalid_configuration_is_rejected_before_any_request(
    harness, kwargs, setting
):
    identity = {
        "project_id": 12345,
        "subject_token": StaticSource(),
        **kwargs.pop("identity", {}),
    }
    kwargs.setdefault("host", "https://us.i.posthog.com")

    with pytest.raises(ValueError) as raised:
        Client(
            PROJECT_TOKEN,
            sync_mode=True,
            send=False,
            workload_identity=WorkloadIdentity(**identity),
            **kwargs,
        )

    assert setting in str(raised.value)
    assert "user:pass" not in str(raised.value)
    assert harness.tokens.requests == [] and harness.definitions.calls == []


def test_a_workload_identity_of_another_type_is_rejected():
    with pytest.raises(ValueError, match="posthog.WorkloadIdentity"):
        Client(
            PROJECT_TOKEN,
            sync_mode=True,
            send=False,
            workload_identity={"project_id": 1},
        )


@pytest.mark.parametrize(
    "host, app_host, exchange_host, allow_http, audience",
    [
        ("https://us.i.posthog.com", None, None, False, "https://us.posthog.com"),
        ("https://eu.i.posthog.com", None, None, False, "https://eu.posthog.com"),
        ("https://EU.posthog.com:443/", None, None, False, "https://eu.posthog.com"),
        ("https://app.posthog.com", None, None, False, "https://us.posthog.com"),
        (
            "https://proxy.example.com",
            "https://posthog.example.com/",
            None,
            False,
            "https://posthog.example.com",
        ),
        # A set exchange_host overrides app_host, which is then not checked.
        (
            "https://proxy.example.com",
            "https://user:pass@ignored.example.com",
            "https://us.i.posthog.com/",
            False,
            "https://us.posthog.com",
        ),
        (
            "http://localhost:8010",
            None,
            "http://localhost:8010",
            True,
            "http://localhost:8010",
        ),
        # Only https values map to the app host.
        (
            "https://proxy.example.com",
            None,
            "http://us.posthog.com",
            True,
            "http://us.posthog.com",
        ),
    ],
)
def test_the_exchange_host_is_the_audience(
    harness, host, app_host, exchange_host, allow_http, audience
):
    source = StaticSource()
    client = Client(
        PROJECT_TOKEN,
        sync_mode=True,
        send=False,
        host=host,
        app_host=app_host,
        workload_identity=WorkloadIdentity(
            project_id="12345",
            subject_token=source,
            exchange_host=exchange_host,
            allow_http=allow_http,
        ),
    )

    client._load_feature_flags()

    assert source.audiences == [audience]
    assert harness.tokens.requests[0]["url"] == f"{audience}/oauth/token"
    assert (
        harness.tokens.requests[0]["form"]["resource"]
        == f"{audience}/api/projects/12345"
    )
    assert harness.definitions.calls[0]["host"] == client.host


# The token exchange request


def test_the_exchange_request_has_the_token_exchange_form(harness):
    client = harness.client(source=StaticSource(" subject-token-1\n"))

    client._load_feature_flags()

    assert harness.journal == ["exchange", "definitions"]
    assert harness.tokens.requests[0]["form"] == {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "subject_token": "subject-token-1",
        "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
        "resource": "https://us.posthog.com/api/projects/12345",
    }
    assert harness.definitions.calls[0]["auth"] == "Bearer workload-token-1"
    assert f"token={PROJECT_TOKEN}" in harness.definitions.calls[0]["url"]
    assert evaluates_locally(client)


def _streamed_response(status: int, body: bytes, headers=None) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = body
    response._content_consumed = True
    response.headers.update(headers or {})
    return response


def test_the_exchange_post_sends_a_form_without_credentials_or_redirects():
    session = mock.Mock()
    session.post.return_value = _streamed_response(
        302, b"", {"Location": "https://elsewhere.example.com/oauth/token"}
    )

    with mock.patch.object(wi, "_get_session", return_value=session):
        response = wi._post_token_exchange(
            "https://us.posthog.com/oauth/token", {"subject_token": "s"}, 7.5
        )

    _, kwargs = session.post.call_args
    prepared = requests.Request(
        "POST", "https://us.posthog.com/oauth/token", headers={"Authorization": "x"}
    ).prepare()
    assert response.status_code == 302
    assert kwargs["allow_redirects"] is False
    assert kwargs["timeout"] == 7.5
    assert kwargs["data"] == "subject_token=s"
    assert kwargs["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
    assert "Authorization" not in kwargs["auth"](prepared).headers


# Token sources


def test_the_file_is_read_on_every_exchange(harness, tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text("subject-token-1\n")
    client = harness.client(source=file_subject_token(token_file))
    harness.tokens.every = lambda n: issue(f"workload-token-{n}", 600)
    client._load_feature_flags()
    token_file.write_text("subject-token-2")

    harness.clock.advance(minutes=10)
    client._load_feature_flags()

    assert harness.tokens.subject_tokens == ["subject-token-1", "subject-token-2"]


@pytest.mark.parametrize(
    "setup, fragments",
    [
        (lambda path: None, ["does not exist", "volume", "mounted"]),
        (lambda path: path.write_text(" \n"), ["is empty", "not written"]),
        (lambda path: path.mkdir(), ["could not read"]),
    ],
    ids=["missing", "empty", "unreadable"],
)
def test_a_file_source_failure_names_the_path_and_cause(
    harness, tmp_path, caplog, setup, fragments
):
    token_file = tmp_path / "token"
    setup(token_file)
    client = harness.client(source=file_subject_token(token_file))

    with caplog.at_level(logging.ERROR, logger="posthog"):
        client._load_feature_flags()

    [error] = failures(harness.events)
    assert (error.code, error.terminal) == ("subject_token_unavailable", False)
    for text in [str(token_file), *fragments]:
        assert text in error.message
    assert [r.levelno for r in caplog.records] == [logging.ERROR]
    assert harness.tokens.requests == [] and harness.definitions.calls == []


async def _async_source(audience: str) -> str:
    return "subject-token-async"


@pytest.mark.parametrize(
    "source, subject_token",
    [
        (lambda audience: "  subject-token-1\n", "subject-token-1"),
        (_async_source, "subject-token-async"),
    ],
)
def test_a_caller_supplied_source_can_be_sync_or_async(harness, source, subject_token):
    client = harness.client(source=source)

    client._load_feature_flags()

    assert harness.tokens.subject_tokens == [subject_token]


def _raises(audience: str) -> str:
    raise RuntimeError("no token yet")


@pytest.mark.parametrize(
    "source",
    [_raises, lambda audience: "", lambda audience: " \n", lambda audience: None],
    ids=["raises", "empty", "whitespace", "not-a-string"],
)
def test_a_failing_source_is_contained(harness, source):
    client = harness.client(source=source)

    client._load_feature_flags()

    [error] = failures(harness.events)
    assert (error.code, error.terminal) == ("subject_token_unavailable", False)
    assert harness.tokens.requests == []


def _gcp_session(response=None, error=None):
    session = mock.Mock()
    if error is not None:
        session.get.side_effect = error
    else:
        session.get.return_value = response
    return session


def test_the_gcp_source_asks_the_metadata_server_for_the_audience():
    session = _gcp_session(_streamed_response(200, b"gcp-subject-token\n"))

    with mock.patch.object(wi, "_new_direct_session", return_value=session):
        token = gcp_subject_token()("https://us.posthog.com")

    (url,), kwargs = session.get.call_args
    assert token == "gcp-subject-token"
    assert url == (
        "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts"
        "/default/identity?audience=https%3A%2F%2Fus.posthog.com"
    )
    assert kwargs["headers"] == {"Metadata-Flavor": "Google"}
    assert kwargs["allow_redirects"] is False


def test_the_gcp_source_bypasses_environment_proxies():
    assert wi._new_direct_session().trust_env is False


@pytest.mark.parametrize(
    "session",
    [
        _gcp_session(
            _streamed_response(
                302, b"", {"Location": "https://elsewhere.example.com/identity"}
            )
        ),
        _gcp_session(_streamed_response(404, b"not found")),
        _gcp_session(_streamed_response(200, b"  ")),
        _gcp_session(error=requests.ConnectionError("unreachable")),
    ],
    ids=["redirect", "not-found", "empty", "unreachable"],
)
def test_a_gcp_source_failure_says_why(harness, session):
    client = harness.client(source=gcp_subject_token())

    with mock.patch.object(wi, "_new_direct_session", return_value=session):
        client._load_feature_flags()

    [error] = failures(harness.events)
    assert (error.code, error.terminal) == ("subject_token_unavailable", False)
    assert "could not issue an identity token" in error.message
    assert "not running on Google Cloud" in error.message
    assert session.get.call_count == 1


# The token exchange response


def test_the_expiry_counts_from_when_the_request_was_sent(harness):
    client = harness.client()
    harness.tokens.every = lambda n: issue("workload-token-1", 900)
    harness.tokens.during = lambda: harness.clock.advance(seconds=5)

    client._load_feature_flags()

    assert harness.events == [WorkloadExchangeEvent(expires_at=utc(minutes=15))]


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b'{"access_token": "workload-token-1", "token_type": "Bearer"}',
        b'{"access_token": "", "expires_in": 3600}',
        b'{"access_token": 7, "expires_in": 3600}',
        b'{"access_token": "workload-token-1", "expires_in": 0}',
        b'{"access_token": "workload-token-1", "expires_in": "3600"}',
        b'{"access_token": "workload-token-1", "expires_in": true}',
    ],
)
def test_an_unreadable_success_response_is_a_failed_exchange(harness, body):
    client = harness.client()
    harness.tokens.next = [wi._ExchangeResponse(200, None, body)]

    client._load_feature_flags()

    [error] = failures(harness.events)
    assert (error.code, error.terminal, error.status_code) == (
        "server_error",
        False,
        200,
    )
    assert harness.definitions.calls == []


@pytest.mark.parametrize(
    "response, code, terminal",
    [
        (
            refuse(
                400,
                {"error": "invalid_grant", "error_code": "workload_no_matching_policy"},
            ),
            "workload_no_matching_policy",
            True,
        ),
        (refuse(400, {"error": "invalid_target"}), "invalid_target", True),
        (refuse(403), "exchange_rejected", True),
        (refuse(302), "exchange_rejected", True),
        (refuse(429), "rate_limited", False),
        (
            refuse(429, {"error_code": "workload_exchange_budget"}),
            "workload_exchange_budget",
            False,
        ),
        (refuse(503), "server_error", False),
        (refuse(500, {"error": "server_error_x"}), "server_error_x", False),
        (requests.ConnectionError("refused"), "network_error", False),
        (requests.Timeout("slow"), "network_error", False),
    ],
)
def test_a_failed_exchange_has_the_servers_code_or_the_sdks(
    harness, response, code, terminal
):
    client = harness.client()
    harness.tokens.next = [response]

    client._load_feature_flags()

    [error] = failures(harness.events)
    assert (error.code, error.terminal) == (code, terminal)


def test_a_refusal_carries_the_servers_description_and_details(harness):
    client = harness.client()
    harness.tokens.next = [
        refuse(
            400,
            {
                "error": "invalid_grant",
                "error_code": "workload_policy_request_pending",
                "error_description": "Approve the request for audience https://us.posthog.com",
                "approval_url": "https://us.posthog.com/approve/example",
                "project_id": 12345,
            },
        )
    ]

    client._load_feature_flags()

    [error] = failures(harness.events)
    assert error.message == "Approve the request for audience https://us.posthog.com"
    assert error.details == {
        "approval_url": "https://us.posthog.com/approve/example",
        "project_id": 12345,
    }
    assert error.status_code == 400


# Definitions requests and the refresh point


def test_the_first_evaluation_loads_definitions_with_a_workload_token(harness):
    client = harness.client(poll_interval=3600)

    try:
        assert evaluates_locally(client)
    finally:
        client.shutdown()

    assert harness.definitions.auths == ["Bearer workload-token-1"]


def test_a_cached_token_is_reused_while_it_is_fresh(harness):
    client = harness.client()
    client._load_feature_flags()

    harness.clock.advance(seconds=30)
    client._load_feature_flags()

    assert len(harness.tokens.requests) == 1
    assert harness.definitions.auths == ["Bearer workload-token-1"] * 2


@pytest.mark.parametrize("random, refresh_minute", [(0.0, 48), (1.0, 42)])
def test_the_token_is_refreshed_with_a_fifth_of_its_life_left_plus_jitter(
    harness, random, refresh_minute
):
    client = harness.client(random=random)
    client._load_feature_flags()

    harness.clock.advance(minutes=41)
    client._load_feature_flags()
    exchanges_before = len(harness.tokens.requests)
    harness.clock.advance(minutes=refresh_minute - 41)
    client._load_feature_flags()

    assert exchanges_before == 1
    assert len(harness.tokens.requests) == 2
    assert harness.definitions.auths[-1] == "Bearer workload-token-2"


def test_a_short_lived_token_keeps_a_60_second_margin(harness):
    client = harness.client()
    harness.tokens.every = lambda n: issue(f"workload-token-{n}", 120)
    client._load_feature_flags()

    harness.clock.advance(seconds=60)
    client._load_feature_flags()

    assert len(harness.tokens.requests) == 2


def test_concurrent_refreshes_share_one_exchange(harness):
    client = harness.client()
    exchange_started, release, second_waiting = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )

    def slow_exchange():
        exchange_started.set()
        assert release.wait(5)

    harness.tokens.during = slow_exchange
    original_result = wi._Exchange.result

    def result(call):
        second_waiting.set()
        return original_result(call)

    with mock.patch.object(wi._Exchange, "result", result):
        first = threading.Thread(target=client._load_feature_flags)
        first.start()
        assert exchange_started.wait(5)
        second = threading.Thread(target=client._load_feature_flags)
        second.start()
        waiting = second_waiting.wait(5)
        release.set()
        first.join(5)
        second.join(5)

    assert waiting
    assert len(harness.tokens.requests) == 1
    assert harness.definitions.auths == ["Bearer workload-token-1"] * 2


def test_the_exchange_timeout_is_the_definitions_request_timeout(harness):
    client = harness.client()

    client._load_feature_flags()

    assert client._workload_tokens._timeout == harness.definitions.calls[0]["timeout"]
    assert harness.tokens.requests[0]["timeout"] <= client._workload_tokens._timeout


def test_a_source_that_outlives_the_timeout_fails_and_blocks_no_further_call(harness):
    release = threading.Event()
    calls: List[str] = []

    def hung_source(audience: str) -> str:
        calls.append(audience)
        release.wait(5)
        return "subject-token-1"

    client = harness.client(source=hung_source)
    client._workload_tokens._timeout = 0.05

    client._load_feature_flags()
    harness.clock.advance(minutes=10)
    client._load_feature_flags()
    release.set()

    first, second = failures(harness.events)
    assert first.code == second.code == "subject_token_unavailable"
    assert "did not return within" in first.message
    assert "has not returned from its previous call" in second.message
    assert len(calls) == 1
    assert harness.tokens.requests == []


def test_a_token_request_that_outlives_the_timeout_is_a_network_error(harness):
    release = threading.Event()
    client = harness.client()
    client._workload_tokens._timeout = 0.05
    harness.tokens.during = lambda: release.wait(5)

    client._load_feature_flags()
    release.set()

    [error] = failures(harness.events)
    assert (error.code, error.terminal) == ("network_error", False)
    assert harness.definitions.calls == []


def test_shutdown_cancels_a_running_exchange_without_reporting_it(harness, caplog):
    started, release = threading.Event(), threading.Event()

    def hung_source(audience: str) -> str:
        started.set()
        release.wait(5)
        return "subject-token-1"

    client = harness.client(source=hung_source)
    refresh = threading.Thread(target=client._load_feature_flags)

    with caplog.at_level(logging.WARNING, logger="posthog"):
        refresh.start()
        assert started.wait(5)
        client.shutdown()
        refresh.join(5)
    release.set()

    assert not refresh.is_alive()
    assert harness.events == [] and caplog.records == []
    assert client._workload_tokens._retry_at == 0.0
    assert harness.definitions.calls == []


def test_a_fork_during_an_exchange_does_not_block_the_child(harness):
    client = harness.client()
    # The parent's exchange thread does not exist in the child.
    client._workload_tokens._inflight = wi._Exchange()
    client._workload_tokens._source_running = True

    client._reinit_after_fork()
    client._load_feature_flags()

    assert harness.definitions.auths == ["Bearer workload-token-1"]


# Unauthorized definitions responses


def test_a_rejected_token_is_replaced_and_the_request_retried_once(harness):
    client = harness.client()
    client._load_feature_flags()
    harness.definitions.next = [unauthorized()]

    client._load_feature_flags()

    assert len(harness.tokens.requests) == 2
    assert harness.definitions.auths[-2:] == [
        "Bearer workload-token-1",
        "Bearer workload-token-2",
    ]
    assert evaluates_locally(client)


def test_a_flags_service_that_rejects_every_token_costs_one_exchange_every_5_minutes(
    harness, caplog
):
    client = harness.client(debug=True)
    client._load_feature_flags()
    harness.definitions.every = unauthorized()

    def refresh():
        before = len(harness.definitions.calls)
        client._load_feature_flags()
        return len(harness.definitions.calls) - before, len(harness.tokens.requests)

    with caplog.at_level(logging.ERROR, logger="posthog"):
        assert refresh() == (2, 2)
    harness.clock.advance(minutes=1)
    assert refresh() == (1, 2)
    harness.clock.advance(minutes=1)
    assert refresh() == (1, 2)
    harness.clock.advance(minutes=3)
    assert refresh() == (2, 3)

    assert harness.definitions.auths[1:3] == [
        "Bearer workload-token-1",
        "Bearer workload-token-2",
    ]
    assert harness.definitions.auths[3:5] == ["Bearer workload-token-2"] * 2
    assert harness.definitions.auths[-2:] == [
        "Bearer workload-token-2",
        "Bearer workload-token-3",
    ]
    assert evaluates_locally(client)
    assert any("workload trust policy" in r.getMessage() for r in caplog.records)


def test_a_401_while_an_exchange_retry_is_pending_does_not_start_the_window(harness):
    client = harness.client()
    client._load_feature_flags()
    harness.tokens.next = [refuse(429, retry_after="30")]
    harness.definitions.next = [unauthorized()]

    harness.clock.advance(minutes=50)
    client._load_feature_flags()
    assert len(harness.tokens.requests) == 2
    assert harness.definitions.auths[1:] == ["Bearer workload-token-1"]

    harness.clock.advance(seconds=10)
    client._load_feature_flags()
    assert len(harness.tokens.requests) == 2
    assert len(harness.definitions.calls) == 2

    harness.tokens.next = [issue("workload-token-2"), issue("workload-token-3")]
    harness.definitions.next = [unauthorized()]
    harness.clock.advance(seconds=20)
    client._load_feature_flags()
    assert len(harness.tokens.requests) == 4
    assert harness.definitions.auths[-2:] == [
        "Bearer workload-token-2",
        "Bearer workload-token-3",
    ]
    assert evaluates_locally(client)


def test_a_401_on_an_old_token_retries_with_the_newer_cached_one():
    source = _token_source()
    source._token, source._expires_at, source._refresh_at = "new", 100.0, 50.0
    # Inside the 5-minute window of an earlier 401.
    source._unauthorized_at = 0.0

    assert source.retry_after_unauthorized("old") is True
    assert source._token == "new"


def test_a_401_while_an_exchange_runs_drops_the_token_and_waits_for_it():
    source = _token_source()
    source._token, source._expires_at = "rejected", 100.0
    source._inflight = wi._Exchange()

    assert source.retry_after_unauthorized("rejected") is True
    assert source._token is None
    assert source._unauthorized_at is None


def test_a_failed_exchange_after_a_401_is_reported_instead_of_the_401(harness, caplog):
    client = harness.client()
    client._load_feature_flags()
    harness.definitions.next = [unauthorized()]
    harness.tokens.next = [refuse(503)]

    with caplog.at_level(logging.WARNING, logger="posthog"):
        client._load_feature_flags()

    assert len(harness.definitions.calls) == 2
    assert [e.code for e in failures(harness.events)] == ["server_error"]
    assert not any(
        "Error loading feature flags" in r.getMessage() for r in caplog.records
    )
    assert evaluates_locally(client)


# A failed exchange never stops flag evaluation


def test_a_failed_refresh_keeps_the_definitions_and_the_current_token(harness):
    client = harness.client()
    client._load_feature_flags()
    harness.tokens.every = lambda n: refuse(503)

    harness.clock.advance(minutes=50)
    client._load_feature_flags()

    assert len(harness.tokens.requests) == 2
    assert harness.definitions.auths[-1] == "Bearer workload-token-1"
    assert evaluates_locally(client)


def test_an_expired_token_stops_definitions_requests_but_not_evaluation(harness):
    client = harness.client()
    client._load_feature_flags()
    harness.tokens.every = lambda n: refuse(503)

    harness.clock.advance(minutes=61)
    client._load_feature_flags()
    # Before the failed exchange's retry time.
    harness.clock.advance(seconds=0.5)
    client._load_feature_flags()

    assert len(harness.tokens.requests) == 2
    assert len(harness.definitions.calls) == 1
    assert evaluates_locally(client)


def test_evaluation_before_any_definitions_does_not_raise_on_a_refused_exchange(
    harness,
):
    client = harness.client(debug=True)
    harness.tokens.every = lambda n: refuse(
        400, {"error_code": "workload_no_matching_policy"}
    )

    with mock.patch("posthog.client.flags", return_value={"flags": {}}) as remote:
        client.evaluate_flags("user-123", flag_keys=["beta-ui"])

    assert remote.called
    assert harness.definitions.calls == []


# Exchange retry timing


def test_a_terminal_error_retries_every_5_minutes_and_logs_once(harness, caplog):
    client = harness.client()
    harness.tokens.every = lambda n: refuse(
        400, {"error_code": "workload_no_matching_policy"}
    )

    with caplog.at_level(logging.WARNING, logger="posthog"):
        client._load_feature_flags()
        harness.clock.advance(minutes=4)
        client._load_feature_flags()
        exchanges_before = len(harness.tokens.requests)
        harness.clock.advance(minutes=1)
        client._load_feature_flags()

    assert (exchanges_before, len(harness.tokens.requests)) == (1, 2)
    assert harness.events[0].next_retry == utc(minutes=5)
    assert [r.levelno for r in caplog.records] == [logging.ERROR]
    assert "workload_no_matching_policy" in caplog.records[0].getMessage()


def test_an_error_is_logged_again_after_its_code_changes_or_a_success(harness, caplog):
    client = harness.client()
    policy = refuse(400, {"error_code": "workload_no_matching_policy"})
    issuer = refuse(400, {"error_code": "workload_issuer_not_allowed"})
    harness.tokens.next = [
        policy,
        policy,
        issuer,
        issue("workload-token-1", 60),
        issuer,
    ]

    with caplog.at_level(logging.ERROR, logger="posthog"):
        for _ in range(5):
            client._load_feature_flags()
            harness.clock.advance(minutes=5)

    logged = [r.getMessage() for r in caplog.records]
    assert len(logged) == 3
    assert "workload_no_matching_policy" in logged[0]
    assert "workload_issuer_not_allowed" in logged[1]
    assert "workload_issuer_not_allowed" in logged[2]


@pytest.mark.parametrize(
    "retry_after, next_retry",
    [
        ("120", utc(minutes=2)),
        ("Wed, 01 Jan 2025 00:03:00 GMT", utc(minutes=3)),
        ("86400", utc(minutes=60)),
        ("0", None),
        ("soon", None),
    ],
)
def test_a_429_honours_retry_after_up_to_an_hour(harness, retry_after, next_retry):
    client = harness.client(random=0.5)
    harness.tokens.next = [refuse(429, retry_after=retry_after)]

    client._load_feature_flags()

    [event] = harness.events
    assert event.error.code == "rate_limited"
    # An absent or unusable Retry-After falls back to the first backoff step.
    assert event.next_retry == (next_retry or utc(seconds=1))


def test_a_429_is_not_retried_before_retry_after(harness):
    client = harness.client()
    harness.tokens.next = [refuse(429, retry_after="120")]
    client._load_feature_flags()

    harness.clock.advance(seconds=90)
    client._load_feature_flags()
    exchanges_before = len(harness.tokens.requests)
    harness.clock.advance(seconds=30)
    client._load_feature_flags()

    assert (exchanges_before, len(harness.tokens.requests)) == (1, 2)


def test_a_5xx_ignores_retry_after(harness):
    client = harness.client(random=0.5)
    harness.tokens.next = [refuse(503, retry_after="3600")]

    client._load_feature_flags()

    assert harness.events[0].next_retry == utc(seconds=1)


def test_transient_failures_back_off_up_to_5_minutes(harness):
    client = harness.client(random=0.999)
    harness.tokens.every = lambda n: refuse(503)

    for _ in range(180):
        client._load_feature_flags()
        harness.clock.advance(seconds=10)

    sent = [r["at"] for r in harness.tokens.requests]
    retries = [e.next_retry.timestamp() for e in harness.events]
    delays = [retry - at for at, retry in zip(sent, retries)]
    assert all(e.error.code == "server_error" for e in harness.events)
    assert all(later >= retry for later, retry in zip(sent[1:], retries))
    assert max(delays) == 300
    assert delays[:3] == sorted(delays[:3])


def test_a_terminal_failure_does_not_advance_the_backoff_and_a_success_resets_it(
    harness,
):
    client = harness.client(random=0.5)
    harness.tokens.next = [
        refuse(503),
        refuse(503),
        refuse(400),
        refuse(503),
        issue("workload-token-1", 60),
        refuse(503),
    ]

    for _ in range(6):
        client._load_feature_flags()
        harness.clock.advance(minutes=5)

    delays = [
        (e.next_retry - utc(minutes=5 * i)).total_seconds()
        for i, e in enumerate(harness.events)
        if e.error is not None
    ]
    assert delays == [1, 2, 300, 4, 1]


# Exchange callback


def test_the_callback_reports_failure_then_success(harness):
    client = harness.client()
    harness.tokens.next = [refuse(400, {"error_code": "workload_no_matching_policy"})]
    client._load_feature_flags()

    harness.clock.advance(minutes=5)
    client._load_feature_flags()

    failed, exchanged = harness.events
    assert (failed.error.code, failed.next_retry) == (
        "workload_no_matching_policy",
        utc(minutes=5),
    )
    assert exchanged == WorkloadExchangeEvent(expires_at=utc(minutes=65))
    assert "workload-token-1" not in repr(harness.events)


def test_a_raising_callback_does_not_stop_the_refresh(harness, caplog):
    def on_exchange(event: WorkloadExchangeEvent) -> None:
        raise RuntimeError("callback broke")

    client = harness.client(on_exchange=on_exchange)

    with caplog.at_level(logging.ERROR, logger="posthog"):
        client._load_feature_flags()

    assert evaluates_locally(client)
    assert ["RuntimeError" in r.getMessage() for r in caplog.records] == [True]


def test_tokens_never_reach_the_logs(harness, caplog):
    client = harness.client(source=StaticSource("subject-token-secret"), debug=True)
    harness.tokens.every = lambda n: issue("workload-token-secret")
    harness.definitions.every = unauthorized()

    with caplog.at_level(logging.DEBUG, logger="posthog"):
        client._load_feature_flags()
        harness.tokens.every = lambda n: refuse(
            400, {"error_code": "workload_token_invalid"}
        )
        harness.clock.advance(hours=2)
        client._load_feature_flags()

    logged = caplog.text + repr(harness.events)
    assert caplog.records
    assert "subject-token-secret" not in logged
    assert "workload-token-secret" not in logged


# Other auth, capture and remote flags


def test_remote_flags_keep_the_project_token_and_never_exchange(harness):
    client = harness.client()
    client._load_feature_flags()

    with mock.patch("posthog.client.flags", return_value={"flags": {}}) as remote:
        client.evaluate_flags("user-123", flag_keys=["remote-only"])

    assert remote.call_args.args[0] == PROJECT_TOKEN
    assert len(harness.tokens.requests) == 1


def test_a_secret_key_client_never_exchanges(harness):
    client = Client(
        PROJECT_TOKEN, sync_mode=True, send=False, secret_key="phs_test_secret_key"
    )

    client._load_feature_flags()

    assert client._workload_tokens is None
    assert harness.definitions.auths == ["Bearer phs_test_secret_key"]
    assert harness.tokens.requests == []


def test_features_that_need_a_key_are_unavailable(harness):
    client = harness.client()

    assert client.get_remote_config_payload("remote-config-flag") is None
    assert harness.tokens.requests == [] and harness.definitions.calls == []


class _CacheProvider(FlagDefinitionCacheProvider):
    def __init__(self, should_fetch: bool) -> None:
        self.should_fetch = should_fetch
        self.stored: List[Any] = []

    def get_flag_definitions(self):
        return DEFINITIONS

    def should_fetch_flag_definitions(self) -> bool:
        return self.should_fetch

    def on_flag_definitions_received(self, data) -> None:
        self.stored.append(data)

    def shutdown(self) -> None:
        pass


@pytest.mark.parametrize("should_fetch", [True, False])
def test_with_a_cache_provider_only_the_fetching_instance_exchanges(
    harness, should_fetch
):
    provider = _CacheProvider(should_fetch)
    client = harness.client(flag_definition_cache_provider=provider)

    client._load_feature_flags()

    assert len(harness.tokens.requests) == int(should_fetch)
    assert len(provider.stored) == int(should_fetch)
    assert evaluates_locally(client)


def _token_source() -> wi._WorkloadTokenSource:
    source = wi._WorkloadTokenSource(
        project_id=12345,
        subject_token=StaticSource(),
        exchange_host="https://us.posthog.com",
        on_exchange=None,
        timeout=10,
        log=logging.getLogger("posthog"),
    )
    source._clock = lambda: 10.0
    return source
