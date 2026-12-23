"""Workload identity for local-evaluation flag definitions.

With workload identity, the client fetches local-evaluation flag definitions
with a short-lived PostHog token instead of a long-lived ``secret_key``. The
client exchanges the OIDC token that the platform issues to the workload, such
as a Kubernetes projected service account token, for a PostHog token, and
refreshes it before it expires. A project admin must add a workload trust
policy that matches the workload.

Event capture and remote flag evaluation keep using the project API key.

Examples:
    ```python
    from posthog import Posthog, WorkloadIdentity, file_subject_token

    posthog = Posthog(
        "phc_...",
        host="https://us.i.posthog.com",
        workload_identity=WorkloadIdentity(
            project_id=12345,
            subject_token=file_subject_token("/var/run/secrets/posthog/token"),
        ),
    )
    ```
"""

import inspect
import json
import logging
import math
import os
import random as _random
import threading
import time
from concurrent.futures import CancelledError, Future, InvalidStateError
from concurrent.futures import TimeoutError as FuturesTimeoutError
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, Optional, TypeVar, Union
from urllib.parse import quote, urlencode

import requests

from ._async_utils import _BackgroundEventLoopRunner
from .capture_send import _parse_retry_after
from .request import (
    USER_AGENT,
    APIError,
    _cloud_app_host,
    _json_object,
    _get_flags_session,
    _split_origin,
)

__all__ = [
    "SubjectTokenSource",
    "WorkloadExchangeEvent",
    "WorkloadIdentity",
    "WorkloadIdentityError",
    "file_subject_token",
    "gcp_subject_token",
]

log = logging.getLogger("posthog")

T = TypeVar("T")

# Public API

SubjectTokenSource = Callable[[str], Union[str, Awaitable[str]]]
"""Returns a fresh OIDC token from the platform, issued for the audience it receives.

The audience is the exchange host, such as ``https://us.posthog.com``. The
client calls the source on every exchange and never caches what it returns. It
may return the token or an awaitable of it, and raises to report a failure.
"""


class WorkloadIdentityError(Exception):
    """A failed workload token exchange.

    The client never raises it from flag evaluation or background polling. It
    reaches ``WorkloadIdentity.on_exchange`` and the logs.

    Attributes:
        code: PostHog's ``error_code``, or its OAuth ``error`` when there is no
            ``error_code``, passed through unchanged, so it can be a code not
            listed here. When PostHog sent neither, one of the client's own
            codes: ``SUBJECT_TOKEN_UNAVAILABLE``, ``NETWORK_ERROR``,
            ``RATE_LIMITED``, ``SERVER_ERROR`` or ``EXCHANGE_REJECTED``.
        terminal: True when PostHog refused the exchange with a status other
            than 200, 429 or 5xx, so retrying soon will not help until something
            changes, such as a trust policy. The client retries a terminal
            failure every 5 minutes, a 429 after its ``Retry-After``, and any
            other failure with exponential backoff up to 5 minutes.
        message: PostHog's ``error_description``, or the client's description
            when PostHog sent none.
        status_code: The HTTP status of the exchange response, or ``None`` when
            there was none.
        details: The other fields of PostHog's error response as sent, such as
            the link that approves a pending trust policy request.
    """

    SUBJECT_TOKEN_UNAVAILABLE = "subject_token_unavailable"
    """The token source raised, timed out, or returned an empty token."""

    NETWORK_ERROR = "network_error"
    """The exchange request got no response, for example because it timed out."""

    RATE_LIMITED = "rate_limited"
    """PostHog answered 429 without an error code."""

    SERVER_ERROR = "server_error"
    """PostHog answered 5xx without an error code, or 200 with a body the client can't read."""

    EXCHANGE_REJECTED = "exchange_rejected"
    """PostHog refused the exchange with another status and no error code."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        terminal: bool = False,
        status_code: Optional[int] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(code, message)
        self.code = code
        self.message = message
        self.terminal = terminal
        self.status_code = status_code
        self.details: Dict[str, Any] = details or {}
        # The delay a 429's Retry-After asks for. Kept off the constructor so it
        # stays out of the public signature.
        self._retry_after: Optional[float] = None

    def __str__(self) -> str:
        return f"posthog workload identity: {self.code}: {self.message}"


@dataclass(frozen=True)
class WorkloadExchangeEvent:
    """The outcome of one workload token exchange.

    Attributes:
        expires_at: When the new PostHog token expires (UTC), or ``None`` when
            the exchange failed.
        error: Why the exchange failed, or ``None`` when it succeeded.
        next_retry: The earliest time (UTC) the client exchanges again after a
            failure, or ``None`` when the exchange succeeded.
    """

    expires_at: Optional[datetime] = None
    error: Optional[WorkloadIdentityError] = None
    next_retry: Optional[datetime] = None


@dataclass(frozen=True, kw_only=True)
class WorkloadIdentity:
    """Fetch local-evaluation flag definitions with a short-lived PostHog token.

    Pass it as ``workload_identity`` to ``Client``. It replaces ``secret_key``
    for flag definitions and cannot be combined with ``secret_key`` or
    ``personal_api_key``, so features that need one of those keys, such as
    ``get_remote_config_payload`` and ``emails``, are unavailable. A failed
    exchange never stops flag evaluation: the client keeps the definitions it
    has, keeps using its current token until it expires, and retries.

    Attributes:
        project_id: The ID of the PostHog project the token is for, as an
            integer or a string of digits.
        subject_token: The source of the platform's OIDC token. Use
            ``file_subject_token`` for a token the platform writes to a file,
            such as a Kubernetes projected service account token,
            ``gcp_subject_token`` on Google Cloud, or any callable that takes
            the audience and returns the token.
        exchange_host: The PostHog app host that exchanges tokens, such as
            ``https://posthog.example.com``. The token source gets a token for
            this audience. When unset, it is the client's ``app_host``, or the
            app host of a PostHog Cloud ``host``: ``https://us.posthog.com``
            for ``https://us.i.posthog.com`` and ``https://eu.posthog.com``
            for ``https://eu.i.posthog.com``. Set it for a self-hosted PostHog
            behind an ingestion proxy. It must be an origin with no path,
            credentials, query or fragment.
        on_exchange: Called with a ``WorkloadExchangeEvent`` after every
            exchange, for logs and metrics. It runs on the thread that fetches
            flag definitions, so keep it short. An exception it raises is
            logged and changes nothing else.
        allow_http: Allow an ``http`` exchange host, such as
            ``http://localhost:8010`` during local development. The exchange
            sends the platform's OIDC token, which then travels unencrypted.
    """

    project_id: Union[int, str]
    subject_token: SubjectTokenSource
    exchange_host: Optional[str] = None
    on_exchange: Optional[Callable[[WorkloadExchangeEvent], None]] = field(
        default=None, repr=False
    )
    allow_http: bool = False


# Token sources

_GCP_METADATA_BASE_URL = "http://metadata.google.internal"
_GCP_METADATA_TIMEOUT_SECONDS = 10.0
_GCP_FAILURE = (
    "the Google Cloud metadata server could not issue an identity token, which "
    "usually means the code is not running on Google Cloud or the workload has "
    "no service account attached"
)


class _SubjectTokenUnavailable(OSError):
    """A built-in token source failed; its message is already the one to report."""


def file_subject_token(path: Union[str, "os.PathLike[str]"]) -> SubjectTokenSource:
    """Return a token source that reads the OIDC token from the file at ``path``.

    It reads the file on every exchange and strips surrounding whitespace, so a
    token the platform rotates in place is always current. It ignores the
    audience, because the platform writes the token with the audience set in
    the deployment, such as a Kubernetes projected volume's ``audience``.

    Args:
        path: The token file, such as ``/var/run/secrets/posthog/token``.

    Examples:
        ```python
        from posthog import WorkloadIdentity, file_subject_token

        WorkloadIdentity(
            project_id=12345,
            subject_token=file_subject_token("/var/run/secrets/posthog/token"),
        )
        ```
    """
    token_path = os.fspath(path)

    def read(audience: str) -> str:
        try:
            with open(token_path, encoding="utf-8") as token_file:
                token = token_file.read().strip()
        except FileNotFoundError as exc:
            raise _SubjectTokenUnavailable(
                f"subject token file {token_path} does not exist; the token "
                "volume may not be mounted, or the path may be wrong"
            ) from exc
        except (OSError, UnicodeDecodeError) as exc:
            raise _SubjectTokenUnavailable(
                f"could not read subject token file {token_path}: {exc}"
            ) from exc
        if not token:
            raise _SubjectTokenUnavailable(
                f"subject token file {token_path} is empty; the platform has not "
                "written a token there"
            )
        return token

    return read


class _NoAuth(requests.auth.AuthBase):
    """An explicit auth hook, so requests adds no credentials from ~/.netrc."""

    def __call__(self, request: requests.PreparedRequest) -> requests.PreparedRequest:
        request.headers.pop("Authorization", None)
        return request


_NO_AUTH = _NoAuth()


def _new_direct_session() -> requests.Session:
    session = requests.Session()
    # The metadata server is reachable only directly, never through a proxy
    # from the environment.
    session.trust_env = False
    return session


def gcp_subject_token() -> SubjectTokenSource:
    """Return a token source that gets an identity token from the Google Cloud metadata server.

    It asks for a token for the default service account with the audience the
    client passes, on Compute Engine, Cloud Run, Cloud Functions and GKE. The
    request bypasses any HTTP proxy and does not follow redirects.

    Examples:
        ```python
        from posthog import WorkloadIdentity, gcp_subject_token

        WorkloadIdentity(project_id=12345, subject_token=gcp_subject_token())
        ```
    """

    def fetch(audience: str) -> str:
        url = (
            f"{_GCP_METADATA_BASE_URL}/computeMetadata/v1/instance/service-accounts"
            f"/default/identity?audience={quote(audience, safe='')}"
        )
        session = _new_direct_session()
        try:
            response = session.get(
                url,
                headers={"Metadata-Flavor": "Google"},
                timeout=_GCP_METADATA_TIMEOUT_SECONDS,
                # A redirect would carry the Metadata-Flavor header to another host.
                allow_redirects=False,
            )
        except requests.exceptions.RequestException as exc:
            raise _SubjectTokenUnavailable(
                f"{_GCP_FAILURE}: {type(exc).__name__}"
            ) from exc
        finally:
            session.close()

        if not 200 <= response.status_code <= 299:
            raise _SubjectTokenUnavailable(
                f"{_GCP_FAILURE} (HTTP {response.status_code})"
            )
        token = response.content.decode("utf-8", errors="replace").strip()
        if not token:
            raise _SubjectTokenUnavailable(f"{_GCP_FAILURE}: the response was empty")
        return token

    return fetch


# Configuration


def _configuration_error(message: str) -> ValueError:
    return ValueError(f"Invalid workload identity configuration: {message}")


def _validated_project_id(project_id: Any) -> int:
    if isinstance(project_id, str) and project_id.isascii() and project_id.isdigit():
        project_id = int(project_id)
    if (
        isinstance(project_id, bool)
        or not isinstance(project_id, int)
        or project_id <= 0
    ):
        raise _configuration_error(
            "workload_identity.project_id must be the ID of the PostHog project, "
            "a positive integer"
        )
    return project_id


def _configured_exchange_host(value: str, setting: str, allow_http: bool) -> str:
    """Validate a caller-set exchange host before PostHog Cloud mapping, which
    would otherwise silently drop credentials, a query or a fragment and change
    the audience."""
    parts = _split_origin(value)
    if parts is None or parts.path:
        raise _configuration_error(
            f"{setting} must be an https origin, such as https://posthog.example.com, "
            "without credentials, a path, a query or a fragment"
        )
    if parts.scheme == "http" and not allow_http:
        raise _configuration_error(
            f"{setting} must use https; set workload_identity.allow_http=True to "
            "allow http during local development"
        )
    return _cloud_app_host(value) or value


def _resolve_exchange_host(
    identity: WorkloadIdentity, app_host: Optional[str], host: str
) -> str:
    if identity.exchange_host is not None and not isinstance(
        identity.exchange_host, str
    ):
        raise _configuration_error(
            "workload_identity.exchange_host must be a string, such as "
            "https://posthog.example.com"
        )
    for value, setting in (
        (identity.exchange_host, "workload_identity.exchange_host"),
        (app_host, "app_host"),
    ):
        if isinstance(value, str) and value.strip():
            return _configured_exchange_host(
                value.strip().rstrip("/"), setting, identity.allow_http
            )

    # A custom host is often an ingestion proxy, which must not receive the
    # subject token, so the exchange host is never guessed from it.
    cloud = _cloud_app_host(host)
    if cloud is None:
        raise _configuration_error(
            "set workload_identity.exchange_host to your PostHog app host: the "
            "client's host is not PostHog Cloud, so the exchange host can't be "
            "derived from it, and app_host is not set"
        )
    return cloud


def _create_token_source(
    identity: Any,
    *,
    secret_key: Optional[str],
    personal_api_key: Optional[str],
    app_host: Optional[str],
    host: str,
    timeout: float,
) -> "_WorkloadTokenSource":
    """Validate the client's workload identity settings and build its token source.

    Raises ``ValueError`` naming the offending setting, before any request.
    """
    if not isinstance(identity, WorkloadIdentity):
        raise _configuration_error(
            "workload_identity must be a posthog.WorkloadIdentity, got "
            f"{type(identity).__name__}"
        )
    for key, setting in (
        (secret_key, "secret_key"),
        (personal_api_key, "personal_api_key"),
    ):
        if isinstance(key, str) and key.strip():
            raise _configuration_error(
                f"workload_identity cannot be combined with {setting}; workload "
                f"identity replaces the key, so remove {setting}"
            )
    project_id = _validated_project_id(identity.project_id)
    if not callable(identity.subject_token):
        raise _configuration_error(
            "workload_identity.subject_token must be a token source, such as "
            "posthog.file_subject_token(path) or posthog.gcp_subject_token()"
        )
    if identity.on_exchange is not None and not callable(identity.on_exchange):
        raise _configuration_error("workload_identity.on_exchange must be callable")
    return _WorkloadTokenSource(
        project_id=project_id,
        subject_token=identity.subject_token,
        exchange_host=_resolve_exchange_host(identity, app_host, host),
        on_exchange=identity.on_exchange,
        timeout=timeout,
    )


# HTTP and response parsing

_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:token-exchange"
_SUBJECT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:jwt"


@dataclass(frozen=True)
class _ExchangeResponse:
    status_code: int
    retry_after: Optional[str]
    body: bytes


@dataclass(frozen=True)
class _IssuedToken:
    token: str = field(repr=False)
    lifetime: float
    # The token expires its lifetime after the request was sent, never after
    # the response arrived.
    sent_at: float

    @property
    def expires_at(self) -> float:
        return self.sent_at + self.lifetime


def _post_token_exchange(
    url: str, form: Dict[str, str], timeout: float
) -> _ExchangeResponse:
    # The flags session has no adapter retries: the token source owns retries.
    response = _get_flags_session().post(
        url,
        data=urlencode(form),
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
        timeout=timeout,
        # The request body carries the subject token, so it must not follow a
        # redirect to another host.
        allow_redirects=False,
        auth=_NO_AUTH,
    )
    return _ExchangeResponse(
        status_code=response.status_code,
        retry_after=response.headers.get("Retry-After"),
        body=response.content,
    )


def _subject_token_unavailable(message: str) -> WorkloadIdentityError:
    return WorkloadIdentityError(
        WorkloadIdentityError.SUBJECT_TOKEN_UNAVAILABLE, message
    )


def _timed_out(code: str, what: str, timeout: float) -> WorkloadIdentityError:
    return WorkloadIdentityError(
        code, f"{what} did not complete within {timeout:g} seconds"
    )


def _unexpected_error(exc: BaseException) -> WorkloadIdentityError:
    return WorkloadIdentityError(
        WorkloadIdentityError.NETWORK_ERROR,
        f"the token exchange failed ({type(exc).__name__})",
    )


def _detached(error: WorkloadIdentityError) -> WorkloadIdentityError:
    """``error`` without its traceback and chained exceptions. Their frames hold
    the subject token and the workload token as local variables, and a failed
    request holds the exchange form, so a tool that records an exception's
    locals, such as an error tracker in ``on_exchange``, could record them."""
    error.__cause__ = None
    error.__context__ = None
    return error.with_traceback(None)


def _retry_after_seconds(header: Optional[str]) -> Optional[float]:
    seconds = _parse_retry_after(header)
    if seconds is None or not math.isfinite(seconds) or seconds <= 0:
        return None
    return seconds


def _error_from_response(response: _ExchangeResponse) -> WorkloadIdentityError:
    fields = _json_object(response.body)

    def text(name: str) -> Optional[str]:
        value = fields.pop(name, None)
        return value if isinstance(value, str) and value else None

    error_code, oauth_error = text("error_code"), text("error")
    description = text("error_description")
    status = response.status_code
    # A 5xx follows the transient backoff even with a Retry-After, so a failing
    # server can't pause exchanges for longer than the backoff cap.
    if status == 429:
        fallback, terminal = WorkloadIdentityError.RATE_LIMITED, False
    elif status >= 500:
        fallback, terminal = WorkloadIdentityError.SERVER_ERROR, False
    else:
        fallback, terminal = WorkloadIdentityError.EXCHANGE_REJECTED, True
    error = WorkloadIdentityError(
        error_code or oauth_error or fallback,
        description or f"the token exchange returned HTTP {status}",
        terminal=terminal,
        status_code=status,
        details=fields,
    )
    if status == 429:
        error._retry_after = _retry_after_seconds(response.retry_after)
    return error


def _issued_from_response(response: _ExchangeResponse, sent_at: float) -> _IssuedToken:
    fields = _json_object(response.body)
    access_token, expires_in = fields.get("access_token"), fields.get("expires_in")
    lifetime = 0.0
    if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool):
        # An expiry that is not a date, such as NaN or one past the year 9999,
        # is as unusable as a missing one.
        with suppress(OverflowError, OSError, ValueError):
            _utc(sent_at + expires_in)
            lifetime = float(expires_in)
    if not isinstance(access_token, str) or not access_token or lifetime <= 0:
        raise WorkloadIdentityError(
            WorkloadIdentityError.SERVER_ERROR,
            "the token exchange response has no access_token or valid expires_in",
            status_code=response.status_code,
        )
    return _IssuedToken(token=access_token, lifetime=lifetime, sent_at=sent_at)


# Token state

_REFRESH_FRACTION = 0.2
_MIN_REFRESH_MARGIN_SECONDS = 60.0
_REFRESH_JITTER = 0.1

_BACKOFF_BASE_SECONDS = 1.0
_BACKOFF_JITTER = 0.25
_MAX_BACKOFF_SECONDS = 300.0
# 2 ** 9 seconds already passes the 300-second cap.
_MAX_BACKOFF_EXPONENT = 9
_RUNNER_CLOSE_TIMEOUT_SECONDS = 1.0
_TERMINAL_RETRY_SECONDS = 300.0
_MAX_RETRY_AFTER_SECONDS = 3600.0
_UNAUTHORIZED_EXCHANGE_INTERVAL_SECONDS = 300.0


def _utc(timestamp: float) -> datetime:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc)


def _logs_as_error(error: WorkloadIdentityError) -> bool:
    # These need someone to change something, such as a trust policy or a
    # token volume mount, so they are logged once rather than on every retry.
    return (
        error.terminal or error.code == WorkloadIdentityError.SUBJECT_TOKEN_UNAVAILABLE
    )


def _describe(error: WorkloadIdentityError) -> str:
    if not error.details:
        return str(error)
    return (
        f"{error} (details: {json.dumps(error.details, sort_keys=True, default=str)})"
    )


class _WorkloadTokenSource:
    """Exchanges the platform's OIDC token for a PostHog token and caches it
    until it is due for a refresh. It has no timer: ``send`` checks it before
    each definitions request."""

    def __init__(
        self,
        *,
        project_id: int,
        subject_token: SubjectTokenSource,
        exchange_host: str,
        on_exchange: Optional[Callable[[WorkloadExchangeEvent], None]],
        timeout: float,
    ) -> None:
        self.exchange_host = exchange_host
        self._token_url = f"{exchange_host}/oauth/token"
        self._resource = f"{exchange_host}/api/projects/{project_id}"
        self._subject_token = subject_token
        self._on_exchange = on_exchange
        self._timeout = timeout
        self._clock: Callable[[], float] = time.time
        self._random: Callable[[], float] = _random.random

        self._lock = threading.Lock()
        self._issued: Optional[_IssuedToken] = None
        self._refresh_at = 0.0
        self._retry_at = 0.0
        # Consecutive transient failures since the last success; sets the backoff.
        self._failures = 0
        # Code of the last failure logged at error level, so a failure that
        # repeats on every retry is logged once.
        self._logged_code: Optional[str] = None
        # Resolves to None when the exchange failed and no valid token is left.
        # The failure itself is logged and reported where it happens and never
        # raised to waiters: raising would give the error that on_exchange
        # received frames that hold this object and its token.
        self._inflight: Optional["Future[Optional[str]]"] = None
        # The running attempt, which shutdown cancels.
        self._attempt: Optional["Future[_IssuedToken]"] = None
        self._unauthorized_at: Optional[float] = None
        # The worker thread of an attempt the caller gave up on, until it
        # finishes: its event is set once the source returned. A hung source
        # or request holds one thread at most.
        self._busy_attempt: Optional[threading.Event] = None
        # Async sources share one loop, so a client bound to a loop on the first
        # exchange still works on the next.
        self._runner: Optional[_BackgroundEventLoopRunner] = None
        self._closed = False
        # Whether an exchange has finished, so a caller that would rather not
        # wait still waits for the first one, as a first definitions load does.
        self._exchanged = False

    def send(self, request: Callable[[str], T], *, wait: bool = True) -> Optional[T]:
        """Call ``request`` with a valid workload token, and on a 401 send it at
        most once more, as "Unauthorized definitions responses" requires.

        Returns None without calling ``request`` when there is no valid token
        and the exchange for one failed or was cancelled; that failure is
        already logged and reported. A 401 that ends the refresh is raised as
        the ``APIError``.

        With ``wait=False``, as for a load that a flag evaluation starts, only
        the first exchange is waited for. A later one runs on its own thread
        while ``request`` goes out with the still-valid token, or not at all.
        """
        token = self._usable_token(wait)
        if token is None:
            return None
        try:
            return request(token)
        except APIError as error:
            if error.status != 401 or not self._retry_after_unauthorized(token):
                raise
        token = self._usable_token(wait)
        return None if token is None else request(token)

    def close(self) -> None:
        """Cancel the running exchange and any later one, at client shutdown."""
        with self._lock:
            self._closed = True
            attempt, runner, self._runner = self._attempt, self._runner, None
        if attempt is not None:
            attempt.cancel()
        if runner is not None:
            # A source stuck in executor work must not hold shutdown up.
            runner.close(timeout=_RUNNER_CLOSE_TIMEOUT_SECONDS)

    def _reinit_after_fork(self) -> None:
        # The exchange and event loop threads do not survive fork(), and the
        # lock may have been held by one of them. The cached token stays valid
        # in the child, but gets a new refresh point so that forked workers do
        # not all refresh on the same tick.
        self._lock = threading.Lock()
        self._inflight = None
        self._attempt = None
        self._runner = None
        self._busy_attempt = None
        if self._issued is not None:
            self._refresh_at = self._refresh_point(self._issued)

    def _usable_token(self, wait: bool = True) -> Optional[str]:
        try:
            token = self._access_token(wait)
        except CancelledError:
            token = None
        if token is None:
            log.debug(
                "[FEATURE FLAGS] No valid workload token; skipping the flag definitions request"
            )
        return token

    def _valid_token(self, now: float) -> Optional[str]:
        issued = self._issued
        return issued.token if issued is not None and now < issued.expires_at else None

    def _access_token(self, wait: bool = True) -> Optional[str]:
        """The cached token, or a new one when the cached one is due for a refresh.

        A failed exchange returns the cached token while it is still valid.
        Returns None when there is no valid token: the exchange for one failed,
        or ``wait`` is False and it runs on its own thread. Raises
        ``CancelledError`` once the client is shutting down.
        """
        with self._lock:
            if self._closed:
                raise CancelledError()
            now = self._clock()
            token = self._valid_token(now)
            if token is not None and now < self._refresh_at:
                return token
            running = self._inflight
            in_background = not wait and self._exchanged
            if running is None:
                if now < self._retry_at:
                    return token
                self._inflight = Future()
        if in_background:
            if running is None:
                self._start_background_exchange()
            return token
        if running is not None:
            return running.result()
        return self._exchange()

    def _start_background_exchange(self) -> None:
        """Run the exchange that the caller claimed in ``_inflight`` on its own
        thread. It reports and logs its outcome as any exchange does."""

        def run() -> None:
            # Shutdown cancelled it, which is not reported.
            with suppress(CancelledError):
                self._exchange()

        thread = threading.Thread(
            target=run, name="posthog-workload-identity-refresh", daemon=True
        )
        try:
            thread.start()
        except BaseException:
            self._abandon_inflight()
            raise

    def _retry_after_unauthorized(self, rejected: str) -> bool:
        """Decide what a definitions request does after PostHog answered 401 to
        ``rejected``, and report whether it may send the request once more with
        the token ``_access_token`` returns next. The steps, in order:

        1. The cached token is valid and is not ``rejected``: retry with it.
        2. An exchange is in flight: drop ``rejected`` if cached, retry after it.
        3. A 401 started an exchange less than 5 minutes ago: no retry, and the
           cached token stays.
        4. A failed exchange's retry time has not passed: drop ``rejected`` if
           cached, no retry.
        5. Otherwise: drop ``rejected`` if cached, start the 5-minute window,
           and retry after a new exchange.

        Only step 5 starts the window, so a retry that costs no exchange never
        delays the exchange a later 401 needs.
        """
        with self._lock:
            now = self._clock()
            token = self._valid_token(now)
            if token is not None and token != rejected:
                return True
            if self._inflight is not None:
                self._drop(rejected)
                return True
            if (
                self._unauthorized_at is not None
                and now
                < self._unauthorized_at + _UNAUTHORIZED_EXCHANGE_INTERVAL_SECONDS
            ):
                return False
            self._drop(rejected)
            if now < self._retry_at:
                return False
            self._unauthorized_at = now
            return True

    def _drop(self, token: str) -> None:
        if self._issued is not None and self._issued.token == token:
            self._issued = None

    def _refresh_point(self, issued: _IssuedToken) -> float:
        # The random part of the margin spreads the refreshes of replicas that
        # started together, so they do not all exchange at the same moment.
        lifetime = issued.lifetime
        margin = max(_REFRESH_FRACTION * lifetime, _MIN_REFRESH_MARGIN_SECONDS)
        jitter = self._random() * _REFRESH_JITTER * lifetime
        return issued.expires_at - margin - jitter

    def _retry_delay(self, error: WorkloadIdentityError) -> float:
        if error.terminal:
            return _TERMINAL_RETRY_SECONDS
        if error._retry_after is not None:
            return min(error._retry_after, _MAX_RETRY_AFTER_SECONDS)
        exponent = min(self._failures - 1, _MAX_BACKOFF_EXPONENT)
        delay = _BACKOFF_BASE_SECONDS * 2**exponent
        delay *= 1 + _BACKOFF_JITTER * (2 * self._random() - 1)
        return min(delay, _MAX_BACKOFF_SECONDS)

    def _exchange(self) -> Optional[str]:
        """Run the exchange claimed in ``_inflight``, log and report its outcome,
        and return the valid token it leaves, if any."""
        issued: Optional[_IssuedToken] = None
        error: Optional[WorkloadIdentityError] = None
        try:
            issued = self._attempt_exchange()
        except WorkloadIdentityError as exc:
            # Before it reaches on_exchange.
            error = _detached(exc)
        except CancelledError:
            self._abandon_inflight()
            raise
        except Exception as exc:
            error = _unexpected_error(exc)
        except BaseException:
            self._abandon_inflight()
            raise

        level: Optional[int] = None
        next_retry: Optional[datetime] = None
        running: Optional["Future[Optional[str]]"] = None
        try:
            with self._lock:
                running, self._inflight = self._inflight, None
                self._exchanged = True
                now = self._clock()
                if issued is not None:
                    self._issued = issued
                    self._refresh_at = self._refresh_point(issued)
                    self._failures = 0
                    self._retry_at = 0.0
                    self._logged_code = None
                    token: Optional[str] = issued.token
                    event = WorkloadExchangeEvent(expires_at=_utc(issued.expires_at))
                else:
                    assert error is not None
                    if not error.terminal:
                        self._failures += 1
                    self._retry_at = now + self._retry_delay(error)
                    token = self._valid_token(now)
                    next_retry = _utc(self._retry_at)
                    event = WorkloadExchangeEvent(error=error, next_retry=next_retry)
                    if not _logs_as_error(error):
                        level = logging.WARNING
                    elif error.code != self._logged_code:
                        level = logging.ERROR
                        self._logged_code = error.code

            if running is not None:
                running.set_result(token)
        finally:
            # Does nothing once settled. An unexpected error above must not
            # leave waiters blocked on the detached future.
            if running is not None:
                running.cancel()
        if level is not None and error is not None and next_retry is not None:
            when = (
                "every 5 minutes"
                if error.terminal
                else f"after {next_retry.isoformat()}"
            )
            log.log(
                level,
                "[FEATURE FLAGS] Workload identity token exchange failed, retrying %s: %s",
                when,
                _describe(error),
            )
        self._notify(event)
        return token

    def _abandon_inflight(self) -> None:
        # Waiters on a shared exchange would otherwise block forever.
        with self._lock:
            running, self._inflight = self._inflight, None
        if running is not None:
            running.cancel()

    def _notify(self, event: WorkloadExchangeEvent) -> None:
        if self._on_exchange is None:
            return
        try:
            self._on_exchange(event)
        except Exception as exc:
            # The type only: the exception's text can hold data the callback
            # was handling.
            log.error(
                "[FEATURE FLAGS] workload_identity.on_exchange raised %s; the "
                "exchange result is unchanged",
                type(exc).__name__,
            )

    def _attempt_exchange(self) -> _IssuedToken:
        """Run one exchange attempt on a worker thread. The caller stops waiting
        at the timeout or at shutdown, even when the source or the request
        ignores both, and the worker's late result is then discarded."""
        attempt: "Future[_IssuedToken]" = Future()
        source_returned = threading.Event()
        with self._lock:
            if self._closed:
                raise CancelledError()
            busy = self._busy_attempt
            if busy is not None and not busy.is_set():
                raise _subject_token_unavailable(
                    "the subject token source has not returned from its previous call"
                )
            if busy is not None:
                raise WorkloadIdentityError(
                    WorkloadIdentityError.NETWORK_ERROR,
                    "the previous token exchange request has not finished",
                )
            self._busy_attempt = source_returned
            self._attempt = attempt
        deadline = time.monotonic() + self._timeout
        worker = threading.Thread(
            target=self._run_attempt,
            args=(attempt, source_returned, deadline),
            name="posthog-workload-identity-exchange",
            daemon=True,
        )
        try:
            worker.start()
        except BaseException:
            with self._lock:
                self._busy_attempt = None
                self._attempt = None
            raise
        try:
            # Wakes at completion, at the timeout, or when shutdown cancels it.
            attempt.exception(self._timeout)
        except (FuturesTimeoutError, CancelledError):
            pass

        with self._lock:
            self._attempt = None
            closed = self._closed
        # A cancelled attempt discards the worker's late result. Cancelling
        # fails only when the worker has already finished.
        timed_out = attempt.cancel()
        if closed:
            # Shutdown cancels the attempt even when the worker finished
            # meanwhile: closing the async runner can fail the source in that
            # window, and a cancelled exchange is never reported.
            raise CancelledError()
        if not timed_out:
            return attempt.result()
        if not source_returned.is_set():
            raise _timed_out(
                WorkloadIdentityError.SUBJECT_TOKEN_UNAVAILABLE,
                "the subject token source",
                self._timeout,
            )
        raise _timed_out(
            WorkloadIdentityError.NETWORK_ERROR,
            "the token exchange request",
            self._timeout,
        )

    def _run_attempt(
        self,
        attempt: "Future[_IssuedToken]",
        source_returned: threading.Event,
        deadline: float,
    ) -> None:
        try:
            subject_token = self._call_subject_token(deadline)
            source_returned.set()
            issued = self._request(subject_token, deadline)
        except WorkloadIdentityError as exc:
            error: Optional[BaseException] = exc
        except BaseException as exc:
            error = _unexpected_error(exc)
        else:
            error = None
        # Free the guard before publishing, so the caller's next attempt finds
        # it free.
        with self._lock:
            if self._busy_attempt is source_returned:
                self._busy_attempt = None
        # The caller cancelled the attempt when it stopped waiting.
        with suppress(InvalidStateError):
            if error is None:
                attempt.set_result(issued)
            else:
                attempt.set_exception(error)

    def _await(self, awaitable: Awaitable[Any], deadline: float) -> Any:
        """Await an async source's result, raising ``TimeoutError`` and cancelling
        it at ``deadline``, so a stuck source does not block later exchanges."""
        with self._lock:
            if self._runner is None and not self._closed:
                self._runner = _BackgroundEventLoopRunner()
            runner = self._runner
        if runner is None:
            if inspect.iscoroutine(awaitable):
                awaitable.close()
            raise CancelledError()
        try:
            return runner.run(awaitable, timeout=max(0.0, deadline - time.monotonic()))
        finally:
            # close() may have closed the runner before run() used it, which
            # starts its loop again.
            with self._lock:
                closed = self._closed
            if closed:
                runner.close(timeout=_RUNNER_CLOSE_TIMEOUT_SECONDS)

    def _call_subject_token(self, deadline: float) -> str:
        try:
            value: Any = self._subject_token(self.exchange_host)
            if inspect.isawaitable(value):
                value = self._await(value, deadline)
        except _SubjectTokenUnavailable as exc:
            raise _subject_token_unavailable(str(exc)) from exc
        except BaseException as exc:
            if isinstance(exc, TimeoutError) and time.monotonic() >= deadline:
                raise _timed_out(
                    WorkloadIdentityError.SUBJECT_TOKEN_UNAVAILABLE,
                    "the subject token source",
                    self._timeout,
                ) from exc
            # The type only: the exception's text could hold the token.
            raise _subject_token_unavailable(
                f"the subject token source raised {type(exc).__name__}"
            ) from exc

        if not isinstance(value, str):
            raise _subject_token_unavailable(
                f"the subject token source returned {type(value).__name__}, not a string"
            )
        token = value.strip()
        if not token:
            raise _subject_token_unavailable(
                "the subject token source returned an empty token"
            )
        return token

    def _request(self, subject_token: str, deadline: float) -> _IssuedToken:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _timed_out(
                WorkloadIdentityError.NETWORK_ERROR,
                "the token exchange request",
                self._timeout,
            )
        form = {
            "grant_type": _GRANT_TYPE,
            "subject_token": subject_token,
            "subject_token_type": _SUBJECT_TOKEN_TYPE,
            "resource": self._resource,
        }
        sent_at = self._clock()
        try:
            response = _post_token_exchange(self._token_url, form, remaining)
        except requests.exceptions.RequestException as exc:
            raise WorkloadIdentityError(
                WorkloadIdentityError.NETWORK_ERROR,
                f"the token exchange request failed ({type(exc).__name__}): {exc}",
            ) from exc
        if response.status_code != 200:
            raise _error_from_response(response)
        return _issued_from_response(response, sent_at)
