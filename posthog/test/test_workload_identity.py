"""Workload identity: local-evaluation flag definitions with an exchanged workload token.

The token endpoint (``_post_token_exchange``) and the definitions request
(``posthog.client.get``) are faked, and the token source reads a fake clock, so
no test touches the network or sleeps. Hosts, tokens and project IDs are invented.
"""

import asyncio
import cProfile
import json
import logging
import threading
import time
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Union
from unittest import mock

import pytest
import requests
from freezegun import freeze_time

import posthog.workload_identity as wi
from posthog.client import Client
from posthog.emails import EmailError
from posthog.flag_definition_cache import FlagDefinitionCacheProvider
from posthog.request import APIError, GetResponse
from posthog.test.capture_helpers import patch_capture_send, sent_batch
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
    """Fakes ``POST {exchange host}/oauth/token``. Unless ``next`` or ``every``
    says otherwise, the nth exchange issues ``workload-token-n`` for ``lifetime``
    seconds."""

    def __init__(self, journal: List[str], clock: FakeClock) -> None:
        self.journal = journal
        self.clock = clock
        self.requests: List[Dict[str, Any]] = []
        self.next: List[Response] = []
        self.every: Optional[Response] = None
        self.lifetime = 3600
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
            response = self.every
        else:
            response = issue(f"workload-token-{n}", self.lifetime)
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
            {
                "auth": f"Bearer {api_key}",
                "url": url,
                "host": host,
                "timeout": timeout,
                "etag": etag,
            }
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
        subject_token: Any = None,
        random: float = 0.0,
        project_id: Any = 12345,
        exchange_host: Optional[str] = None,
        allow_http: bool = False,
        on_exchange: Optional[Callable[[WorkloadExchangeEvent], None]] = None,
        **kwargs: Any,
    ) -> Client:
        kwargs.setdefault("host", "https://us.i.posthog.com")
        kwargs.setdefault("send", False)
        # With polling, a first evaluation starts a poller thread that outlives
        # the test and its fakes.
        kwargs.setdefault("poll_interval", 0)
        client = Client(
            PROJECT_TOKEN,
            sync_mode=True,
            workload_identity=WorkloadIdentity(
                project_id=project_id,
                subject_token=subject_token or StaticSource(),
                exchange_host=exchange_host,
                allow_http=allow_http,
                on_exchange=on_exchange or self.events.append,
            ),
            **kwargs,
        )
        token_source = client._workload_tokens
        assert token_source is not None
        token_source._clock = self.clock.now
        token_source._random = lambda: random
        client._definition_load_clock = self.clock.now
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


def only_failure(events: List[WorkloadExchangeEvent]) -> WorkloadIdentityError:
    [error] = failures(events)
    return error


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
        ({"project_id": 0}, "project_id"),
        ({"project_id": -1}, "project_id"),
        ({"project_id": "12a"}, "project_id"),
        ({"project_id": True}, "project_id"),
        ({"subject_token": "not-a-source"}, "subject_token"),
        ({"host": "https://proxy.example.com"}, "exchange_host"),
        ({"host": "us.i.posthog.com"}, "exchange_host"),
        ({"host": "https://us.i.posthog.com/ingest"}, "exchange_host"),
        ({"exchange_host": "http://posthog.example.com"}, "exchange_host"),
        ({"exchange_host": "https://posthog.example.com/app"}, "exchange_host"),
        ({"exchange_host": "https://us.i.posthog.com?"}, "exchange_host"),
        ({"exchange_host": "https://us.i.posthog.com#"}, "exchange_host"),
        ({"exchange_host": "posthog.example.com"}, "exchange_host"),
        ({"exchange_host": b"https://posthog.example.com"}, "exchange_host"),
        (
            {"exchange_host": "https://user:pass@us.i.posthog.com?x=1#y"},
            "exchange_host",
        ),
        ({"app_host": "https://user:pass@us.posthog.com"}, "app_host"),
        ({"app_host": "http://posthog.example.com"}, "app_host"),
    ],
)
def test_an_invalid_configuration_is_rejected_before_any_request(
    harness, kwargs, setting
):
    with pytest.raises(ValueError) as raised:
        harness.client(**kwargs)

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
    client = harness.client(
        subject_token=source,
        project_id="12345",
        host=host,
        app_host=app_host,
        exchange_host=exchange_host,
        allow_http=allow_http,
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
    client = harness.client(subject_token=StaticSource(" subject-token-1\n"))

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

    with mock.patch.object(wi, "_get_flags_session", return_value=session):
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
    client = harness.client(subject_token=file_subject_token(token_file))
    harness.tokens.lifetime = 600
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
    client = harness.client(subject_token=file_subject_token(token_file))
    caplog.clear()  # The polling-off startup warning.

    with caplog.at_level(logging.ERROR, logger="posthog"):
        client._load_feature_flags()

    error = only_failure(harness.events)
    assert (error.code, error.terminal) == ("subject_token_unavailable", False)
    for text in [str(token_file), *fragments]:
        assert text in error.message
    assert [r.levelno for r in caplog.records] == [logging.ERROR]
    assert harness.tokens.requests == [] and harness.definitions.calls == []


def test_an_async_source_runs_on_one_event_loop_across_exchanges(harness):
    loops: List[asyncio.AbstractEventLoop] = []

    async def source(audience: str) -> str:
        loops.append(asyncio.get_running_loop())
        return "subject-token-async"

    client = harness.client(subject_token=source)
    try:
        client._load_feature_flags()
        harness.clock.advance(hours=1)
        client._load_feature_flags()
    finally:
        client.shutdown()

    assert harness.tokens.subject_tokens == ["subject-token-async"] * 2
    assert loops[0] is loops[1]


def _raises(audience: str) -> str:
    raise RuntimeError("no token yet")


@pytest.mark.parametrize(
    "source",
    [_raises, lambda audience: "", lambda audience: " \n", lambda audience: None],
    ids=["raises", "empty", "whitespace", "not-a-string"],
)
def test_a_failing_source_is_contained(harness, source):
    client = harness.client(subject_token=source)

    client._load_feature_flags()

    error = only_failure(harness.events)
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
    client = harness.client(subject_token=gcp_subject_token())

    with mock.patch.object(wi, "_new_direct_session", return_value=session):
        client._load_feature_flags()

    error = only_failure(harness.events)
    assert (error.code, error.terminal) == ("subject_token_unavailable", False)
    assert "could not issue an identity token" in error.message
    assert "not running on Google Cloud" in error.message
    assert session.get.call_count == 1


# The token exchange response


def test_the_expiry_counts_from_when_the_request_was_sent(harness):
    client = harness.client()
    harness.tokens.lifetime = 900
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

    error = only_failure(harness.events)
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

    error = only_failure(harness.events)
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

    error = only_failure(harness.events)
    assert error.message == "Approve the request for audience https://us.posthog.com"
    assert error.details == {
        "approval_url": "https://us.posthog.com/approve/example",
        "project_id": 12345,
    }
    assert error.status_code == 400


# Definitions requests and the refresh point


def test_the_first_evaluation_loads_definitions_with_a_workload_token(harness):
    client = harness.client()

    assert evaluates_locally(client)
    assert harness.definitions.auths == ["Bearer workload-token-1"]


def test_a_cached_token_is_reused_while_it_is_fresh(harness):
    client = harness.client()
    client._load_feature_flags()

    harness.clock.advance(seconds=30)
    client._load_feature_flags()

    assert len(harness.tokens.requests) == 1
    assert harness.definitions.auths == ["Bearer workload-token-1"] * 2


@pytest.mark.parametrize(
    "random, first, not_yet, due",
    [
        # A fifth of the hour left, plus up to a tenth of it as jitter.
        (0.0, issue("workload-token-1"), 47 * 60, 48 * 60),
        (1.0, issue("workload-token-1"), 41 * 60, 42 * 60),
        # A short-lived token keeps a 60-second margin.
        (0.0, issue("workload-token-1", 120), 59, 60),
        (0.5, refuse(429, retry_after="120"), 119, 120),
        (0.5, refuse(400), 299, 300),
    ],
    ids=["refresh", "refresh-jitter", "short-lived", "429", "terminal"],
)
def test_no_exchange_before_the_due_time(harness, random, first, not_yet, due):
    client = harness.client(random=random)
    harness.tokens.next = [first]
    client._load_feature_flags()

    harness.clock.advance(seconds=not_yet)
    client._load_feature_flags()
    exchanges_before = len(harness.tokens.requests)
    harness.clock.advance(seconds=due - not_yet)
    client._load_feature_flags()

    assert (exchanges_before, len(harness.tokens.requests)) == (1, 2)


class _ObservedFuture(Future):
    waiting = threading.Event()

    def result(self, timeout=None):
        self.waiting.set()
        return super().result(timeout)


def test_concurrent_refreshes_share_one_exchange(harness):
    client = harness.client()
    exchange_started, release = threading.Event(), threading.Event()

    def slow_exchange():
        exchange_started.set()
        assert release.wait(5)

    harness.tokens.during = slow_exchange
    _ObservedFuture.waiting = threading.Event()

    with mock.patch.object(wi, "Future", _ObservedFuture):
        first = threading.Thread(target=client._load_feature_flags)
        first.start()
        assert exchange_started.wait(5)
        second = threading.Thread(target=client._load_feature_flags)
        second.start()
        waiting = _ObservedFuture.waiting.wait(5)
        release.set()
        first.join(5)
        second.join(5)

    assert waiting
    assert len(harness.tokens.requests) == 1
    assert harness.definitions.auths == ["Bearer workload-token-1"] * 2


def test_a_source_that_outlives_the_timeout_fails_and_blocks_no_further_call(harness):
    release = threading.Event()
    calls: List[str] = []

    def hung_source(audience: str) -> str:
        calls.append(audience)
        release.wait(5)
        return "subject-token-1"

    client = harness.client(subject_token=hung_source)
    client._workload_tokens._timeout = 0.05

    client._load_feature_flags()
    harness.clock.advance(minutes=10)
    client._load_feature_flags()
    release.set()

    first, second = failures(harness.events)
    assert first.code == second.code == "subject_token_unavailable"
    assert "did not complete within" in first.message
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

    error = only_failure(harness.events)
    assert (error.code, error.terminal) == ("network_error", False)
    assert harness.definitions.calls == []


def test_shutdown_cancels_a_running_exchange_without_reporting_it(harness, caplog):
    started, release = threading.Event(), threading.Event()

    def hung_source(audience: str) -> str:
        started.set()
        release.wait(5)
        return "subject-token-1"

    client = harness.client(subject_token=hung_source)
    caplog.clear()  # The polling-off startup warning.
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


def test_a_source_that_fails_as_shutdown_starts_is_not_reported(harness, caplog):
    # Closing the async runner at shutdown fails a running async source, and
    # the worker can finish before the waiting caller sees the shutdown.
    holder: Dict[str, Client] = {}

    def source_failing_at_shutdown(audience: str) -> str:
        tokens = holder["client"]._workload_tokens
        with tokens._lock:
            tokens._closed = True
        raise RuntimeError("event loop closed")

    client = harness.client(subject_token=source_failing_at_shutdown)
    caplog.clear()  # The polling-off startup warning.
    holder["client"] = client

    with caplog.at_level(logging.WARNING, logger="posthog"):
        client._load_feature_flags()

    assert harness.events == [] and caplog.records == []
    assert client._workload_tokens._retry_at == 0.0
    assert harness.definitions.calls == []


def test_a_stalled_exchange_request_holds_one_thread_at_most(harness):
    release = threading.Event()
    client = harness.client()
    client._workload_tokens._timeout = 0.05
    harness.tokens.during = lambda: release.wait(5)

    client._load_feature_flags()
    harness.clock.advance(minutes=10)
    client._load_feature_flags()

    first, second = failures(harness.events)
    assert first.code == second.code == "network_error"
    assert "did not complete within" in first.message
    assert "has not finished" in second.message
    assert len(harness.tokens.requests) == 1

    release.set()
    deadline = time.monotonic() + 5
    while client._workload_tokens._busy_attempt is not None:
        assert time.monotonic() < deadline
        time.sleep(0.001)
    harness.tokens.during = None
    harness.clock.advance(minutes=10)
    client._load_feature_flags()
    assert evaluates_locally(client)


def test_an_async_source_stuck_in_a_thread_does_not_hold_up_shutdown(harness):
    release = threading.Event()

    async def stuck_source(audience: str) -> str:
        await asyncio.to_thread(release.wait, 10)
        return "subject-token-1"

    client = harness.client(subject_token=stuck_source)
    client._workload_tokens._timeout = 0.05
    client._load_feature_flags()

    started = time.monotonic()
    client.shutdown()
    elapsed = time.monotonic() - started
    release.set()

    assert elapsed < 5
    assert only_failure(harness.events).code == "subject_token_unavailable"


def test_a_timed_out_async_source_is_cancelled_and_the_next_exchange_recovers(harness):
    cancelled = threading.Event()
    calls: List[str] = []

    async def stalls_once(audience: str) -> str:
        calls.append(audience)
        if len(calls) == 1:
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                raise
        return "subject-token-2"

    client = harness.client(subject_token=stalls_once)
    client._workload_tokens._timeout = 0.05
    client._load_feature_flags()

    error = only_failure(harness.events)
    assert error.code == "subject_token_unavailable"
    assert "did not complete within" in error.message
    assert cancelled.wait(5)

    client._workload_tokens._timeout = 5
    harness.clock.advance(minutes=10)
    client._load_feature_flags()
    assert harness.tokens.subject_tokens == ["subject-token-2"]
    assert evaluates_locally(client)
    client.shutdown()


def test_an_async_source_that_races_shutdown_leaves_no_event_loop_running(harness):
    source = harness.client()._workload_tokens
    real_run = wi._BackgroundEventLoopRunner.run
    runners = []

    def close_then_run(runner, awaitable, timeout=None):
        runners.append(runner)
        source.close()
        return real_run(runner, awaitable, timeout=timeout)

    async def token() -> str:
        return "subject-token-1"

    with mock.patch.object(wi._BackgroundEventLoopRunner, "run", close_then_run):
        source._await(token(), time.monotonic() + 5)

    [runner] = runners
    assert runner._thread is None


def test_a_source_exception_message_is_not_reported(harness, caplog):
    def leaky_source(audience: str) -> str:
        raise RuntimeError("could not use subject-token-secret")

    client = harness.client(subject_token=leaky_source)
    with caplog.at_level(logging.DEBUG, logger="posthog"):
        client._load_feature_flags()

    error = only_failure(harness.events)
    assert error.code == "subject_token_unavailable"
    assert "RuntimeError" in error.message
    assert "subject-token-secret" not in error.message + caplog.text


def test_the_backoff_stays_capped_after_many_failures(harness):
    client = harness.client()
    harness.tokens.every = refuse(503)
    client._workload_tokens._failures = 5000

    client._load_feature_flags()

    [event] = harness.events
    assert event.error is not None and event.error.code == "server_error"
    assert event.next_retry is not None
    assert event.next_retry - utc() <= timedelta(minutes=5)


@pytest.mark.parametrize(
    "expires_in", ["1e15", "1e308", "1e999", "NaN", "9" * 400], ids=lambda v: v[:5]
)
def test_an_expiry_that_is_not_a_date_is_a_server_error(harness, expires_in):
    client = harness.client()
    body = f'{{"access_token": "workload-token-1", "expires_in": {expires_in}}}'
    harness.tokens.next = [wi._ExchangeResponse(200, None, body.encode())]

    client._load_feature_flags()

    error = only_failure(harness.events)
    assert (error.code, error.status_code) == ("server_error", 200)
    assert harness.definitions.calls == []


def test_an_unexpected_error_after_an_exchange_releases_its_waiters(harness):
    source = _token_source()
    waited_for: Future = Future()
    source._inflight = waited_for

    with mock.patch.object(source, "_refresh_point", side_effect=RuntimeError):
        with pytest.raises(RuntimeError):
            source._exchange()

    assert waited_for.cancelled()


def test_a_fork_during_an_exchange_does_not_block_the_child(harness):
    client = harness.client()
    # The parent's exchange thread does not exist in the child.
    client._workload_tokens._inflight = Future()
    client._workload_tokens._busy_attempt = threading.Event()

    client._reinit_after_fork()
    client._load_feature_flags()

    assert harness.definitions.auths == ["Bearer workload-token-1"]


def test_a_forked_child_draws_its_own_refresh_point(harness):
    client = harness.client(random=0.0)
    client._load_feature_flags()

    client._workload_tokens._random = lambda: 1.0
    client._reinit_after_fork()
    harness.clock.advance(minutes=42)
    client._load_feature_flags()

    assert len(harness.tokens.requests) == 2


# Unauthorized definitions responses


def _issued(token: str) -> wi._IssuedToken:
    return wi._IssuedToken(token=token, lifetime=100.0, sent_at=0.0)


def _refresh_in_flight(source: wi._WorkloadTokenSource) -> None:
    exchange: Future = Future()
    exchange.set_result("exchanged")
    source._inflight = exchange


@pytest.mark.parametrize(
    "state, after_first_request, sent, exchanges, cached, window",
    [
        # 1. Another refresh replaced the rejected token: retry with the newer one.
        (
            {},
            lambda source: setattr(source, "_issued", _issued("newer")),
            ["cached", "newer"],
            0,
            "newer",
            None,
        ),
        # 2. An exchange is in flight: drop the rejected token and use its result.
        ({}, _refresh_in_flight, ["cached", "exchanged"], 0, None, None),
        # 3. A 401 started an exchange less than 5 minutes ago: keep the token.
        ({"_unauthorized_at": 0.0}, None, ["cached"], 0, "cached", 0.0),
        # 4. A failed exchange's retry time has not passed: drop the token.
        (
            {"_retry_at": 20.0},
            None,
            ["cached"],
            0,
            None,
            None,
        ),
        # 5. Otherwise: start the window and retry after a new exchange.
        ({}, None, ["cached", "workload-token-1"], 1, "workload-token-1", 10.0),
    ],
    ids=["newer-token", "in-flight", "window", "retry-pending", "exchange"],
)
def test_a_401_sends_the_request_again_at_most_once(
    harness, state, after_first_request, sent, exchanges, cached, window
):
    source = _token_source()
    source._issued, source._refresh_at = _issued("cached"), 50.0
    for name, value in state.items():
        setattr(source, name, value)
    tokens: List[str] = []

    def request(token: str) -> str:
        tokens.append(token)
        if token != "cached":
            return f"ok {token}"
        if after_first_request is not None:
            after_first_request(source)
        raise unauthorized()

    try:
        outcome: Optional[str] = source.send(request)
    except APIError as error:
        outcome = f"{error.status}"

    assert outcome == (f"ok {sent[-1]}" if len(sent) == 2 else "401")
    assert tokens == sent
    assert len(harness.tokens.requests) == exchanges
    assert (source._valid_token(10.0), source._unauthorized_at) == (cached, window)


def test_a_401_on_the_resent_request_is_raised(harness):
    source = _token_source()

    def request(token: str) -> None:
        raise unauthorized()

    with pytest.raises(APIError):
        source.send(request)

    assert len(harness.tokens.requests) == 2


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


def evaluate_locally(client: Client) -> Optional[Any]:
    flags = client.evaluate_flags(
        "user-123", flag_keys=["beta-ui"], only_evaluate_locally=True
    )
    return flags.get_flag("beta-ui")


def wait_for_exchanges(harness: Harness, count: int) -> None:
    """Wait for exchanges that run on their own thread to report."""
    deadline = time.monotonic() + 5
    while len(harness.events) < count:
        assert time.monotonic() < deadline, "the exchange did not finish"
        time.sleep(0.001)


def test_a_refused_token_before_any_load_does_not_reload_on_every_evaluation(harness):
    client = harness.client(poll_interval=30, enable_local_evaluation=False)
    harness.definitions.every = unauthorized()

    # The first exchange is waited for. The 401's exchange runs on its own
    # thread, so this evaluation does not send the request again.
    assert evaluate_locally(client) is None
    wait_for_exchanges(harness, 2)
    # The new token is refused too, which ends evaluation-started loads.
    assert evaluate_locally(client) is None
    assert evaluate_locally(client) is None

    assert harness.definitions.auths == [
        "Bearer workload-token-1",
        "Bearer workload-token-2",
    ]
    assert client.feature_flags == []

    # A poll after the 5-minute window still refreshes and publishes.
    harness.definitions.every = None
    harness.clock.advance(minutes=5)
    client._load_feature_flags()
    assert evaluates_locally(client)


def test_an_evaluation_does_not_wait_for_an_exchange_retry(harness):
    client = harness.client(poll_interval=30, enable_local_evaluation=False)
    harness.tokens.next = [refuse(503)]
    release = threading.Event()

    # The first exchange is waited for, as a first definitions load is.
    assert evaluate_locally(client) is None
    assert len(harness.tokens.requests) == 1

    harness.clock.advance(minutes=1)
    harness.tokens.during = lambda: release.wait(5)
    started = time.monotonic()
    assert evaluate_locally(client) is None
    assert time.monotonic() - started < 1
    assert harness.definitions.calls == []

    release.set()
    wait_for_exchanges(harness, 2)
    assert evaluate_locally(client) is True
    assert harness.definitions.auths == ["Bearer workload-token-2"]


def test_a_poll_still_waits_for_an_exchange_retry(harness):
    client = harness.client()
    harness.tokens.next = [refuse(503)]
    client._load_feature_flags()

    harness.clock.advance(minutes=1)
    client._load_feature_flags()

    assert harness.definitions.auths == ["Bearer workload-token-2"]
    assert evaluates_locally(client)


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
    harness.tokens.every = refuse(503)

    harness.clock.advance(minutes=50)
    client._load_feature_flags()

    assert len(harness.tokens.requests) == 2
    assert harness.definitions.auths[-1] == "Bearer workload-token-1"
    assert evaluates_locally(client)


def test_an_expired_token_stops_definitions_requests_but_not_evaluation(harness):
    client = harness.client()
    client._load_feature_flags()
    harness.tokens.every = refuse(503)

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
    harness.tokens.every = refuse(400, {"error_code": "workload_no_matching_policy"})

    with mock.patch("posthog.client.flags", return_value={"flags": {}}) as remote:
        client.evaluate_flags("user-123", flag_keys=["beta-ui"])

    assert remote.called
    assert harness.definitions.calls == []


# Exchange retry timing


def test_an_error_is_logged_once_until_its_code_changes_or_a_success(harness, caplog):
    client = harness.client()
    caplog.clear()  # The polling-off startup warning.
    policy = refuse(400, {"error_code": "workload_no_matching_policy"})
    issuer = refuse(400, {"error_code": "workload_issuer_not_allowed"})
    harness.tokens.next = [
        policy,
        policy,
        issuer,
        issue("workload-token-1", 60),
        issuer,
    ]

    with caplog.at_level(logging.WARNING, logger="posthog"):
        for _ in range(5):
            client._load_feature_flags()
            harness.clock.advance(minutes=5)

    logged = [r.getMessage() for r in caplog.records]
    assert [r.levelno for r in caplog.records] == [logging.ERROR] * 3
    assert "workload_no_matching_policy" in logged[0]
    assert "workload_issuer_not_allowed" in logged[1]
    assert "workload_issuer_not_allowed" in logged[2]


@pytest.mark.parametrize(
    "response, next_retry",
    [
        (refuse(429, retry_after="120"), utc(minutes=2)),
        (refuse(429, retry_after="Wed, 01 Jan 2025 00:03:00 GMT"), utc(minutes=3)),
        (refuse(429, retry_after="86400"), utc(minutes=60)),
        # An absent or unusable Retry-After falls back to the first backoff step.
        (refuse(429), utc(seconds=1)),
        (refuse(429, retry_after="0"), utc(seconds=1)),
        (refuse(429, retry_after="inf"), utc(seconds=1)),
        (refuse(429, retry_after="soon"), utc(seconds=1)),
        (refuse(503, retry_after="3600"), utc(seconds=1)),
        (refuse(400, retry_after="10"), utc(minutes=5)),
    ],
    ids=[
        "429-seconds",
        "429-date",
        "429-capped",
        "429-absent",
        "429-zero",
        "429-infinite",
        "429-unreadable",
        "5xx-ignores-retry-after",
        "terminal",
    ],
)
def test_the_retry_time_of_a_failed_exchange(harness, response, next_retry):
    client = harness.client(random=0.5)
    harness.tokens.next = [response]

    with freeze_time(START):
        client._load_feature_flags()

    [event] = harness.events
    assert event.next_retry == next_retry


def test_transient_failures_back_off_up_to_5_minutes(harness):
    client = harness.client(random=0.999)
    harness.tokens.every = refuse(503)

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
    caplog.clear()  # The polling-off startup warning.

    with caplog.at_level(logging.ERROR, logger="posthog"):
        client._load_feature_flags()

    assert evaluates_locally(client)
    assert ["RuntimeError" in r.getMessage() for r in caplog.records] == [True]


def test_tokens_never_reach_the_logs(harness, caplog):
    client = harness.client(
        subject_token=StaticSource("subject-token-secret"), debug=True
    )
    harness.tokens.every = issue("workload-token-secret")
    harness.definitions.every = unauthorized()

    with caplog.at_level(logging.DEBUG, logger="posthog"):
        client._load_feature_flags()
        harness.tokens.every = refuse(400, {"error_code": "workload_token_invalid"})
        harness.clock.advance(hours=2)
        client._load_feature_flags()

    logged = caplog.text + repr(harness.events)
    assert caplog.records
    assert "subject-token-secret" not in logged
    assert "workload-token-secret" not in logged


def reachable_text(error: BaseException) -> str:
    """What an error tracker could record from ``error``: its chained
    exceptions, a failed request's body, and its frames' local variables."""
    seen: List[str] = []
    pending: List[Optional[BaseException]] = [error]
    while pending:
        exc = pending.pop()
        if exc is None:
            continue
        seen.append(repr(exc.args) + repr(vars(exc)))
        seen.append(repr(getattr(getattr(exc, "request", None), "body", None)))
        tb = exc.__traceback__
        while tb is not None:
            seen.extend(repr(value) for value in tb.tb_frame.f_locals.values())
            tb = tb.tb_next
        pending += [exc.__cause__, exc.__context__]
    return "\n".join(seen)


def test_the_callback_error_holds_no_token_in_its_frames_or_causes(harness):
    client = harness.client()
    client._load_feature_flags()
    harness.clock.advance(minutes=50)

    def connection_reset(url: str, form: Dict[str, str], timeout: float):
        # requests keeps the prepared request, form body included.
        request = requests.Request("POST", url, data=form).prepare()
        raise requests.ConnectionError("connection reset", request=request)

    with mock.patch.object(wi, "_post_token_exchange", connection_reset):
        client._load_feature_flags()

    error = only_failure(harness.events)
    assert error.code == "network_error"
    # The refresh still sent the definitions request with the cached token.
    assert harness.definitions.auths[-1] == "Bearer workload-token-1"
    reachable = reachable_text(error)
    assert "subject-token-1" not in reachable
    assert "workload-token-1" not in reachable


def test_a_failed_background_exchange_reports_an_error_without_frames(harness):
    client = harness.client(poll_interval=30, enable_local_evaluation=False)
    harness.tokens.every = refuse(503)
    assert evaluate_locally(client) is None

    harness.clock.advance(minutes=10)
    assert evaluate_locally(client) is None
    wait_for_exchanges(harness, 2)
    exchange_threads = [
        t
        for t in threading.enumerate()
        if t.name == "posthog-workload-identity-refresh"
    ]
    for thread in exchange_threads:
        thread.join(5)

    assert [e.__traceback__ for e in failures(harness.events)] == [None, None]


# Polling, reads and the public load


def test_a_read_with_polling_off_does_not_wait_for_an_exchange_retry(harness):
    client = harness.client()
    harness.tokens.next = [refuse(429, retry_after="1")]
    client.load_feature_flags()
    release = threading.Event()
    harness.tokens.during = lambda: release.wait(5)

    harness.clock.advance(seconds=5)
    assert evaluate_locally(client) is None
    assert len(harness.events) == 1, "the read waited for the exchange"

    release.set()
    wait_for_exchanges(harness, 2)
    assert harness.definitions.calls == []

    harness.clock.advance(seconds=60)
    assert evaluate_locally(client) is True
    assert harness.definitions.auths == ["Bearer workload-token-2"]


def test_a_401_on_a_read_with_polling_off_is_not_sent_again(harness):
    client = harness.client()
    harness.definitions.next = [APIError(403, "Forbidden"), unauthorized()]
    client.load_feature_flags()
    release = threading.Event()
    harness.tokens.during = lambda: release.wait(5)

    harness.clock.advance(seconds=5)
    assert evaluate_locally(client) is None
    assert len(harness.events) == 1, "the read waited for the exchange"

    release.set()
    wait_for_exchanges(harness, 2)
    assert harness.definitions.auths == ["Bearer workload-token-1"] * 2

    harness.clock.advance(seconds=60)
    assert evaluate_locally(client) is True
    assert harness.definitions.auths[2:] == ["Bearer workload-token-2"]


def test_a_manual_load_from_on_exchange_waits_for_its_exchange(harness):
    """A load that a callback makes during a read is not a read-started load."""
    clients: List[Client] = []

    def reload_once(event: WorkloadExchangeEvent) -> None:
        harness.events.append(event)
        if len(harness.events) == 1:
            harness.clock.advance(minutes=10)
            clients[0]._load_feature_flags()

    clients.append(harness.client(on_exchange=reload_once))
    harness.tokens.next = [refuse(503)]
    evaluate_locally(clients[0])

    assert harness.definitions.auths[0] == "Bearer workload-token-2"


def test_evaluating_loaded_definitions_sets_no_context_variable(harness):
    # Every flag evaluation of every client pays for work done here.
    client = Client(
        PROJECT_TOKEN,
        sync_mode=True,
        send=False,
        secret_key="phs_test_secret_key",
        poll_interval=0,
    )
    client.load_feature_flags()

    profile = cProfile.Profile()
    profile.enable()
    try:
        value = evaluate_locally(client)
    finally:
        profile.disable()

    assert value is True
    builtins = [str(entry.code) for entry in profile.getstats()]
    assert [
        name for name in builtins if "ContextVar" in name and "'get'" not in name
    ] == []


@pytest.mark.parametrize("exchange_in_flight", [False, True])
def test_the_default_poller_refreshes_and_stops_at_shutdown(
    harness, exchange_in_flight
):
    client = harness.client(poll_interval=30)
    client.load_feature_flags()
    poller = client.poller
    assert poller is not None and poller.is_alive()
    assert evaluate_locally(client) is True

    release = threading.Event()
    exchanging = threading.Event()

    def during() -> None:
        exchanging.set()
        release.wait(5)

    refresh = threading.Thread(target=poller.execute)
    if exchange_in_flight:
        harness.tokens.during = during
        harness.clock.advance(hours=2)
        refresh.start()
        assert exchanging.wait(5)

    started = time.monotonic()
    client.shutdown()
    assert time.monotonic() - started < 4
    poller.join(5)
    assert not poller.is_alive()
    if exchange_in_flight:
        refresh.join(4)
        assert not refresh.is_alive()
        assert len(harness.events) == 1, "a cancelled exchange was reported"
    release.set()


@pytest.mark.parametrize("poll_interval", [0, None])
def test_disabled_polling_is_logged_at_startup(harness, caplog, poll_interval):
    with caplog.at_level(logging.WARNING, logger="posthog"):
        harness.client(poll_interval=poll_interval)

    assert "Automatic flag definition polling is disabled" in caplog.text


@mock.patch("posthog.client._enable_local_evaluation_deprecation_logged", False)
def test_enable_local_evaluation_false_is_deprecated(harness):
    with pytest.warns(DeprecationWarning, match="enable_local_evaluation=False"):
        harness.client(enable_local_evaluation=False)


def test_an_unmodified_response_keeps_the_definitions(harness):
    client = harness.client()
    harness.definitions.next = [
        GetResponse(data=DEFINITIONS, etag='"v1"'),
        GetResponse(data=None, etag='"v1"', not_modified=True),
    ]

    client.load_feature_flags()
    client.load_feature_flags()

    assert [c["etag"] for c in harness.definitions.calls] == [None, '"v1"']
    assert harness.definitions.auths == ["Bearer workload-token-1"] * 2
    assert evaluates_locally(client)


# Other auth, capture and remote flags


def test_capture_uses_the_project_token_and_never_exchanges(harness):
    client = harness.client(send=True)

    with patch_capture_send() as send:
        client.capture("event", distinct_id="user-123")

    assert send.call_args.args[0] == PROJECT_TOKEN
    assert [e["event"] for e in sent_batch(send)] == ["event"]
    assert harness.tokens.requests == []


def test_emails_still_need_a_secret_key(harness):
    client = harness.client(send=True)

    with pytest.raises(EmailError) as raised:
        client.emails.send(
            to="b@example.com", template_key="hello", subject="Hi", text="Hi"
        )

    assert raised.value.code == "missing_secret_key"
    assert harness.tokens.requests == []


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
    )
    source._clock = lambda: 10.0
    return source
