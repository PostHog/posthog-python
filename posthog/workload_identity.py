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

import asyncio
import inspect
import json
import logging
import math
import os
import random as _random
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple, Union
from urllib.parse import quote, urlencode, urlsplit

import requests

from .request import EU_APP_ENDPOINT, US_APP_ENDPOINT, USER_AGENT, _get_session

__all__ = [
    "SubjectTokenSource",
    "WorkloadExchangeEvent",
    "WorkloadIdentity",
    "WorkloadIdentityError",
    "file_subject_token",
    "gcp_subject_token",
]

SubjectTokenSource = Callable[[str], Union[str, Awaitable[str]]]
"""Returns a fresh OIDC token from the platform, issued for the audience it receives.

The audience is the exchange host, such as ``https://us.posthog.com``. The
client calls the source on every exchange and never caches what it returns. It
may return the token or an awaitable of it, and raises to report a failure.
"""

_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:token-exchange"
_SUBJECT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:jwt"

_REFRESH_FRACTION = 0.2
_MIN_REFRESH_MARGIN_SECONDS = 60.0
_REFRESH_JITTER = 0.1

_BACKOFF_BASE_SECONDS = 1.0
_BACKOFF_JITTER = 0.25
_MAX_BACKOFF_SECONDS = 300.0
_TERMINAL_RETRY_SECONDS = 300.0
_MAX_RETRY_AFTER_SECONDS = 3600.0
_UNAUTHORIZED_EXCHANGE_INTERVAL_SECONDS = 300.0

_EXCHANGE_TIMEOUT_SECONDS = 10.0

_GCP_METADATA_BASE_URL = "http://metadata.google.internal"
_GCP_FAILURE = (
    "the Google Cloud metadata server could not issue an identity token, which "
    "usually means the code is not running on Google Cloud or the workload has "
    "no service account attached"
)

_CLOUD_APP_HOSTS = {
    "us.i.posthog.com": US_APP_ENDPOINT,
    "us.posthog.com": US_APP_ENDPOINT,
    "app.posthog.com": US_APP_ENDPOINT,
    "eu.i.posthog.com": EU_APP_ENDPOINT,
    "eu.posthog.com": EU_APP_ENDPOINT,
}

_EXCHANGE_HOST_SETTING = "workload_identity.exchange_host"
_APP_HOST_SETTING = "app_host"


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
                timeout=_EXCHANGE_TIMEOUT_SECONDS,
                # A redirect would carry the Metadata-Flavor header to another host.
                allow_redirects=False,
                auth=_NO_AUTH,
            )
            try:
                body = response.content
            finally:
                response.close()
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
        token = body.decode("utf-8", errors="replace").strip()
        if not token:
            raise _SubjectTokenUnavailable(f"{_GCP_FAILURE}: the response was empty")
        return token

    return fetch


class _NoAuth(requests.auth.AuthBase):
    """An explicit auth hook, so requests adds no credentials from ~/.netrc."""

    def __call__(self, request: requests.PreparedRequest) -> requests.PreparedRequest:
        request.headers.pop("Authorization", None)
        return request


_NO_AUTH = _NoAuth()


@dataclass(frozen=True)
class _ExchangeResponse:
    status_code: int
    retry_after: Optional[str]
    body: bytes


def _post_token_exchange(
    url: str, form: Dict[str, str], timeout: float
) -> _ExchangeResponse:
    response = _get_session().post(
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
    try:
        return _ExchangeResponse(
            status_code=response.status_code,
            retry_after=response.headers.get("Retry-After"),
            body=response.content,
        )
    finally:
        response.close()


def _configuration_error(message: str) -> ValueError:
    return ValueError(f"Invalid workload identity configuration: {message}")


def _validated_project_id(project_id: Any) -> int:
    if isinstance(project_id, bool):
        value = None
    elif isinstance(project_id, int):
        value = project_id
    elif isinstance(project_id, str) and project_id.isascii() and project_id.isdigit():
        value = int(project_id)
    else:
        value = None
    if value is None or value <= 0:
        raise _configuration_error(
            "workload_identity.project_id must be the ID of the PostHog project, "
            "a positive integer"
        )
    return value


def _validated_configured_host(value: str, setting: str, allow_http: bool) -> str:
    """Validate a caller-set exchange host before PostHog Cloud mapping, which
    would otherwise silently drop credentials, a query or a fragment and change
    the audience."""
    invalid = _configuration_error(
        f"{setting} must be an https origin, such as https://posthog.example.com, "
        "without credentials, a path, a query or a fragment"
    )
    if "?" in value or "#" in value:
        raise invalid
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError:
        raise invalid from None
    if (
        parts.scheme.lower() not in ("http", "https")
        or not parts.hostname
        or "@" in parts.netloc
        or parts.path
    ):
        raise invalid
    if parts.scheme.lower() == "http" and not allow_http:
        raise _configuration_error(
            f"{setting} must use https; set workload_identity.allow_http=True to "
            "allow http during local development"
        )
    return value


def _mapped_cloud_app_host(value: str) -> Optional[str]:
    """The region's app host when ``value`` is exactly a PostHog Cloud https origin."""
    if "?" in value or "#" in value:
        return None
    try:
        parts = urlsplit(value.strip())
        port = parts.port
    except ValueError:
        return None
    if (
        parts.scheme.lower() != "https"
        or "@" in parts.netloc
        or parts.path not in ("", "/")
        or port not in (None, 443)
    ):
        return None
    return _CLOUD_APP_HOSTS.get((parts.hostname or "").lower())


def _resolve_exchange_host(
    identity: WorkloadIdentity, app_host: Optional[str], host: str
) -> str:
    configured: Optional[Tuple[str, str]] = None
    for value, setting in (
        (identity.exchange_host, _EXCHANGE_HOST_SETTING),
        (app_host, _APP_HOST_SETTING),
    ):
        if isinstance(value, str) and value.strip():
            configured = (value.strip().rstrip("/"), setting)
            break

    if configured is not None:
        value, setting = configured
        validated = _validated_configured_host(value, setting, identity.allow_http)
        return _mapped_cloud_app_host(validated) or validated

    # A custom host is often an ingestion proxy, which must not receive the
    # subject token, so the exchange host is never guessed from it.
    cloud = _mapped_cloud_app_host(host)
    if cloud is None:
        raise _configuration_error(
            f"set {_EXCHANGE_HOST_SETTING} to your PostHog app host: the client's "
            "host is not PostHog Cloud, so the exchange host can't be derived "
            "from it, and app_host is not set"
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
    log: logging.Logger,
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
    exchange_host = _resolve_exchange_host(identity, app_host, host)
    return _WorkloadTokenSource(
        project_id=project_id,
        subject_token=identity.subject_token,
        exchange_host=exchange_host,
        on_exchange=identity.on_exchange,
        timeout=timeout,
        log=log,
    )


class _ExchangeCancelled(Exception):
    """The client shut down while the exchange ran; nothing failed."""


@dataclass(frozen=True)
class _IssuedToken:
    token: str = field(repr=False)
    lifetime: float
    # The token expires its lifetime after the request was sent, never after
    # the response arrived.
    sent_at: float


class _Exchange:
    """An exchange that callers share while it runs."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.token: Optional[str] = None
        self.error: Optional[WorkloadIdentityError] = None
        self.cancelled = False

    def result(self) -> str:
        self.done.wait()
        if self.cancelled:
            raise _ExchangeCancelled()
        if self.error is not None:
            raise self.error
        assert self.token is not None
        return self.token


class _Attempt:
    """One exchange attempt on its worker thread. The caller stops waiting at
    the timeout or at shutdown, even when the source or the request ignores
    both, and the worker's late result is then discarded."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.completed = False
        self.source_returned = False
        self.issued: Optional[_IssuedToken] = None
        self.error: Optional[WorkloadIdentityError] = None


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
    try:
        details = json.dumps(error.details, sort_keys=True, default=str)
    except (TypeError, ValueError):
        details = repr(error.details)
    return f"{error} (details: {details})"


def _parse_retry_after(value: Optional[str], now: float) -> Optional[float]:
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = parsedate_to_datetime(value).timestamp() - now
        except (TypeError, ValueError, IndexError):
            return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return seconds


def _error_from_response(
    response: _ExchangeResponse, now: float
) -> WorkloadIdentityError:
    try:
        parsed = json.loads(response.body)
    except ValueError:
        parsed = None
    fields: Dict[str, Any] = dict(parsed) if isinstance(parsed, dict) else {}

    def text(name: str) -> Optional[str]:
        value = fields.pop(name, None)
        return value if isinstance(value, str) and value else None

    error_code, oauth_error, description = (
        text("error_code"),
        text("error"),
        text("error_description"),
    )
    status = response.status_code
    server_code = error_code or oauth_error
    message = description or f"the token exchange returned HTTP {status}"

    if status == 429:
        error = WorkloadIdentityError(
            server_code or WorkloadIdentityError.RATE_LIMITED,
            message,
            status_code=status,
            details=fields,
        )
        error._retry_after = _parse_retry_after(response.retry_after, now)
        return error
    if status >= 500:
        # A 5xx follows the transient backoff even with a Retry-After, so a
        # failing server can't pause exchanges for longer than the backoff cap.
        return WorkloadIdentityError(
            server_code or WorkloadIdentityError.SERVER_ERROR,
            message,
            status_code=status,
            details=fields,
        )
    return WorkloadIdentityError(
        server_code or WorkloadIdentityError.EXCHANGE_REJECTED,
        message,
        terminal=True,
        status_code=status,
        details=fields,
    )


def _issued_from_response(response: _ExchangeResponse, sent_at: float) -> _IssuedToken:
    try:
        parsed = json.loads(response.body)
    except ValueError:
        parsed = None
    access_token = parsed.get("access_token") if isinstance(parsed, dict) else None
    expires_in = parsed.get("expires_in") if isinstance(parsed, dict) else None
    if (
        not isinstance(access_token, str)
        or not access_token
        or isinstance(expires_in, bool)
        or not isinstance(expires_in, (int, float))
        or not math.isfinite(expires_in)
        or expires_in <= 0
    ):
        raise WorkloadIdentityError(
            WorkloadIdentityError.SERVER_ERROR,
            "the token exchange response has no access_token or positive expires_in",
            status_code=response.status_code,
        )
    return _IssuedToken(token=access_token, lifetime=float(expires_in), sent_at=sent_at)


def _run_awaitable(awaitable: Awaitable[str]) -> str:
    async def wait() -> str:
        return await awaitable

    return asyncio.run(wait())


class _WorkloadTokenSource:
    """Exchanges the platform's OIDC token for a PostHog token and caches it
    until it is due for a refresh. It has no timer: callers check it before
    each definitions request."""

    def __init__(
        self,
        *,
        project_id: int,
        subject_token: SubjectTokenSource,
        exchange_host: str,
        on_exchange: Optional[Callable[[WorkloadExchangeEvent], None]],
        timeout: float,
        log: logging.Logger,
    ) -> None:
        self.exchange_host = exchange_host
        self._token_url = f"{exchange_host}/oauth/token"
        self._resource = f"{exchange_host}/api/projects/{project_id}"
        self._subject_token = subject_token
        self._on_exchange = on_exchange
        self._timeout = timeout
        self._log = log
        self._clock: Callable[[], float] = time.time
        self._monotonic: Callable[[], float] = time.monotonic
        self._random: Callable[[], float] = _random.random

        self._lock = threading.Lock()
        self._token: Optional[str] = None
        self._expires_at = 0.0
        self._refresh_at = 0.0
        self._retry_at = 0.0
        # Consecutive transient failures since the last success; sets the backoff.
        self._failures = 0
        self._last_error: Optional[WorkloadIdentityError] = None
        # Code of the last failure logged at error level, so a failure that
        # repeats on every retry is logged once.
        self._logged_code: Optional[str] = None
        self._inflight: Optional[_Exchange] = None
        self._attempt: Optional[_Attempt] = None
        self._unauthorized_at: Optional[float] = None
        # Set while a source call runs, so a hung source holds one thread at most.
        self._source_running = False
        self._closed = False

    def access_token(self) -> str:
        """The cached token, or a new one when the cached one is due for a refresh.

        A failed exchange returns the cached token while it is still valid.
        Raises ``WorkloadIdentityError`` when there is no valid token, and
        ``_ExchangeCancelled`` once the client is shutting down.
        """
        with self._lock:
            if self._closed:
                raise _ExchangeCancelled()
            now = self._clock()
            if self._token is not None and now < self._refresh_at:
                return self._token
            call = self._inflight
            if call is not None:
                owner = False
            else:
                if now < self._retry_at and self._last_error is not None:
                    if self._token is not None and now < self._expires_at:
                        return self._token
                    raise self._last_error
                call = self._inflight = _Exchange()
                owner = True
        if not owner:
            return call.result()
        return self._exchange(call)

    def retry_after_unauthorized(self, rejected: str) -> bool:
        """Decide what a definitions request does after PostHog answered 401 to
        ``rejected``, and report whether it may send the request once more with
        the token ``access_token`` returns next. The steps, in order:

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
            if (
                self._token is not None
                and self._token != rejected
                and now < self._expires_at
            ):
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

    def close(self) -> None:
        """Cancel the running exchange and any later one, at client shutdown."""
        with self._lock:
            self._closed = True
            attempt = self._attempt
        if attempt is not None:
            attempt.wake.set()

    def _reinit_after_fork(self) -> None:
        # The exchange thread does not survive fork(), and the lock may have
        # been held by it. The cached token stays valid in the child.
        self._lock = threading.Lock()
        self._inflight = None
        self._attempt = None
        self._source_running = False

    def _drop(self, token: str) -> None:
        if self._token == token:
            self._token = None
            self._expires_at = self._refresh_at = 0.0

    def _exchange(self, call: _Exchange) -> str:
        issued: Optional[_IssuedToken] = None
        error: Optional[WorkloadIdentityError] = None
        try:
            issued = self._attempt_exchange()
        except WorkloadIdentityError as exc:
            error = exc
        except _ExchangeCancelled:
            with self._lock:
                self._inflight = None
                call.cancelled = True
                call.done.set()
            raise
        except Exception as exc:
            error = WorkloadIdentityError(
                WorkloadIdentityError.NETWORK_ERROR,
                f"the token exchange failed ({type(exc).__name__})",
            )

        event: WorkloadExchangeEvent
        log_error = False
        with self._lock:
            self._inflight = None
            now = self._clock()
            if error is None:
                assert issued is not None
                self._set_token(issued)
                self._failures = 0
                self._retry_at = 0.0
                self._last_error = None
                self._logged_code = None
                call.token = issued.token
                event = WorkloadExchangeEvent(expires_at=_utc(self._expires_at))
            else:
                if not error.terminal:
                    self._failures += 1
                self._retry_at = now + self._retry_delay(error)
                self._last_error = error
                if self._token is not None and now < self._expires_at:
                    call.token = self._token
                else:
                    call.error = error
                event = WorkloadExchangeEvent(
                    error=error, next_retry=_utc(self._retry_at)
                )
                if _logs_as_error(error):
                    log_error = error.code != self._logged_code
                    self._logged_code = error.code
            call.done.set()

        if error is not None and event.next_retry is not None:
            retry = event.next_retry.isoformat()
            if not _logs_as_error(error):
                self._log.warning(
                    "[FEATURE FLAGS] Workload identity token exchange failed, "
                    "retrying after %s: %s",
                    retry,
                    _describe(error),
                )
            elif log_error and error.terminal:
                self._log.error(
                    "[FEATURE FLAGS] Workload identity token exchange failed, "
                    "retrying every 5 minutes: %s",
                    _describe(error),
                )
            elif log_error:
                self._log.error(
                    "[FEATURE FLAGS] Workload identity token exchange failed, "
                    "retrying after %s: %s",
                    retry,
                    _describe(error),
                )
        self._notify(event)
        return call.result()

    def _notify(self, event: WorkloadExchangeEvent) -> None:
        if self._on_exchange is None:
            return
        try:
            self._on_exchange(event)
        except Exception as exc:
            # The type only: the exception's text can hold data the callback
            # was handling.
            self._log.error(
                "[FEATURE FLAGS] workload_identity.on_exchange raised %s; the "
                "exchange result is unchanged",
                type(exc).__name__,
            )

    def _set_token(self, issued: _IssuedToken) -> None:
        # The random part of the margin spreads the refreshes of replicas that
        # started together, so they do not all exchange at the same moment.
        lifetime = issued.lifetime
        margin = max(_REFRESH_FRACTION * lifetime, _MIN_REFRESH_MARGIN_SECONDS)
        jitter = self._random() * _REFRESH_JITTER * lifetime
        self._token = issued.token
        self._expires_at = issued.sent_at + lifetime
        self._refresh_at = self._expires_at - margin - jitter

    def _retry_delay(self, error: WorkloadIdentityError) -> float:
        if error.terminal:
            return _TERMINAL_RETRY_SECONDS
        if error._retry_after is not None:
            return min(error._retry_after, _MAX_RETRY_AFTER_SECONDS)
        delay = _BACKOFF_BASE_SECONDS * 2 ** (self._failures - 1)
        delay *= 1 + _BACKOFF_JITTER * (2 * self._random() - 1)
        return min(delay, _MAX_BACKOFF_SECONDS)

    def _attempt_exchange(self) -> _IssuedToken:
        attempt = _Attempt()
        with self._lock:
            if self._closed:
                raise _ExchangeCancelled()
            if self._source_running:
                raise WorkloadIdentityError(
                    WorkloadIdentityError.SUBJECT_TOKEN_UNAVAILABLE,
                    "the subject token source has not returned from its previous call",
                )
            self._source_running = True
            self._attempt = attempt
        deadline = self._monotonic() + self._timeout
        worker = threading.Thread(
            target=self._run_attempt,
            args=(attempt, deadline),
            name="posthog-workload-identity-exchange",
            daemon=True,
        )
        try:
            worker.start()
        except BaseException:
            with self._lock:
                self._source_running = False
                self._attempt = None
            raise
        attempt.wake.wait(self._timeout)

        with self._lock:
            self._attempt = None
            closed = self._closed
        with attempt.lock:
            if attempt.completed:
                if attempt.error is not None:
                    raise attempt.error
                assert attempt.issued is not None
                return attempt.issued
            if closed:
                raise _ExchangeCancelled()
            source_returned = attempt.source_returned
            # The worker's late result is discarded from here on.
            attempt.completed = True
        if not source_returned:
            raise WorkloadIdentityError(
                WorkloadIdentityError.SUBJECT_TOKEN_UNAVAILABLE,
                f"the subject token source did not return within {self._timeout:g} seconds",
            )
        raise WorkloadIdentityError(
            WorkloadIdentityError.NETWORK_ERROR,
            f"the token exchange request did not complete within {self._timeout:g} seconds",
        )

    def _run_attempt(self, attempt: _Attempt, deadline: float) -> None:
        issued: Optional[_IssuedToken] = None
        error: Optional[WorkloadIdentityError] = None
        try:
            subject_token = self._call_subject_token()
            with attempt.lock:
                attempt.source_returned = True
            issued = self._request(subject_token, deadline)
        except WorkloadIdentityError as exc:
            error = exc
        except BaseException as exc:
            error = WorkloadIdentityError(
                WorkloadIdentityError.NETWORK_ERROR,
                f"the token exchange failed ({type(exc).__name__})",
            )
        finally:
            with attempt.lock:
                if not attempt.completed:
                    attempt.completed = True
                    attempt.issued, attempt.error = issued, error
            attempt.wake.set()

    def _call_subject_token(self) -> str:
        try:
            value: Any = self._subject_token(self.exchange_host)
            if inspect.isawaitable(value):
                value = _run_awaitable(value)
        except _SubjectTokenUnavailable as exc:
            raise WorkloadIdentityError(
                WorkloadIdentityError.SUBJECT_TOKEN_UNAVAILABLE, str(exc)
            ) from exc
        except BaseException as exc:
            raise WorkloadIdentityError(
                WorkloadIdentityError.SUBJECT_TOKEN_UNAVAILABLE,
                f"the subject token source raised {type(exc).__name__}: {exc}",
            ) from exc
        finally:
            with self._lock:
                self._source_running = False

        if not isinstance(value, str):
            raise WorkloadIdentityError(
                WorkloadIdentityError.SUBJECT_TOKEN_UNAVAILABLE,
                f"the subject token source returned {type(value).__name__}, not a string",
            )
        token = value.strip()
        if not token:
            raise WorkloadIdentityError(
                WorkloadIdentityError.SUBJECT_TOKEN_UNAVAILABLE,
                "the subject token source returned an empty token",
            )
        return token

    def _request(self, subject_token: str, deadline: float) -> _IssuedToken:
        remaining = deadline - self._monotonic()
        if remaining <= 0:
            raise WorkloadIdentityError(
                WorkloadIdentityError.NETWORK_ERROR,
                f"the token exchange request did not complete within {self._timeout:g} seconds",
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
            raise _error_from_response(response, self._clock())
        return _issued_from_response(response, sent_at)
