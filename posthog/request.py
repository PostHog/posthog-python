import json
import logging
import math
import re
import socket
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, List, Optional, Tuple, Union, cast
from urllib.parse import SplitResult, quote, urlsplit
from uuid import UUID

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection
from urllib3.exceptions import NewConnectionError
from urllib3.util.retry import Retry

from posthog._logging import _configure_posthog_logging
from posthog.utils import remove_trailing_slash
from posthog.version import VERSION

SocketOptions = List[Tuple[int, int, Union[int, bytes]]]

KEEPALIVE_IDLE_SECONDS = 60
KEEPALIVE_INTERVAL_SECONDS = 60
KEEPALIVE_PROBE_COUNT = 3

# TCP keepalive probes idle connections to prevent them from being dropped.
# SO_KEEPALIVE is cross-platform, but timing options vary:
# - Linux: TCP_KEEPIDLE, TCP_KEEPINTVL, TCP_KEEPCNT
# - macOS: only SO_KEEPALIVE (uses system defaults)
# - Windows: TCP_KEEPIDLE, TCP_KEEPINTVL (since Windows 10 1709)
KEEP_ALIVE_SOCKET_OPTIONS: SocketOptions = list(
    HTTPConnection.default_socket_options
) + [
    (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
]
for attr, value in [
    ("TCP_KEEPIDLE", KEEPALIVE_IDLE_SECONDS),
    ("TCP_KEEPINTVL", KEEPALIVE_INTERVAL_SECONDS),
    ("TCP_KEEPCNT", KEEPALIVE_PROBE_COUNT),
]:
    if hasattr(socket, attr):
        KEEP_ALIVE_SOCKET_OPTIONS.append((socket.SOL_TCP, getattr(socket, attr), value))

_FEATURE_FLAGS_RETRY_BACKOFF_SECONDS = 0.3
_FEATURE_FLAGS_RETRY_HTTP_STATUSES = {502, 504}


def _mask_tokens_in_url(url: str) -> str:
    """Mask token values in URLs for safe logging, keeping first 10 chars visible."""
    return re.sub(r"(token=)([^&]{10})[^&]*", r"\1\2...", url)


@dataclass
class GetResponse:
    """Response from a GET request with ETag support."""

    data: Any
    etag: Optional[str] = None
    not_modified: bool = False


class HTTPAdapterWithSocketOptions(HTTPAdapter):
    """HTTPAdapter with configurable socket options."""

    def __init__(self, *args, socket_options: Optional[SocketOptions] = None, **kwargs):
        self.socket_options = socket_options
        super().__init__(*args, **kwargs)

    def init_poolmanager(self, *args, **kwargs):
        if self.socket_options is not None:
            kwargs["socket_options"] = self.socket_options
        super().init_poolmanager(*args, **kwargs)


def _build_session(socket_options: Optional[SocketOptions] = None) -> requests.Session:
    """Build a session for general requests (remote config, flag definitions, etc.)."""
    adapter = HTTPAdapterWithSocketOptions(
        max_retries=Retry(
            total=2,
            connect=2,
            read=2,
        ),
        socket_options=socket_options,
    )
    session = requests.Session()
    session.mount("https://", adapter)
    return session


def _build_no_retry_session(
    socket_options: Optional[SocketOptions] = None,
) -> requests.Session:
    """Build a session whose adapter never retries; ``flags()`` and capture own retries.

    Capture needs a fresh ``PostHog-Request-Timestamp`` on every physical attempt,
    because capture uses it to correct clock skew.
    """
    adapter = HTTPAdapterWithSocketOptions(
        max_retries=Retry(total=0, connect=0, read=0, status=0),
        socket_options=socket_options,
    )
    session = requests.Session()
    session.mount("https://", adapter)
    return session


_session = _build_session()
_flags_session = _build_no_retry_session()
_capture_session = _build_no_retry_session()
_socket_options: Optional[SocketOptions] = None
_pooling_enabled = True


def _get_session() -> requests.Session:
    if _pooling_enabled:
        return _session
    return _build_session(_socket_options)


def _get_flags_session() -> requests.Session:
    if _pooling_enabled:
        return _flags_session
    return _build_no_retry_session(_socket_options)


def _get_capture_session() -> requests.Session:
    if _pooling_enabled:
        return _capture_session
    return _build_no_retry_session(_socket_options)


def reset_sessions() -> None:
    """
    Reset the global sessions. This should be called after a fork to ensure
    that the child process does not use the parent's connection pool.
    """
    global _session, _flags_session, _capture_session
    if _session:
        _session.close()
    if _flags_session:
        _flags_session.close()
    if _capture_session:
        _capture_session.close()
    _session = _build_session(_socket_options)
    _flags_session = _build_no_retry_session(_socket_options)
    _capture_session = _build_no_retry_session(_socket_options)


def set_socket_options(socket_options: Optional[SocketOptions]) -> None:
    """
    Configure socket options for all SDK HTTP connections.

    Call this during initialization, before making API requests. Pass ``None``
    to reset to the default socket behavior.

    Args:
        socket_options: A list of ``(level, option, value)`` tuples accepted by
            urllib3/``socket.setsockopt()``, or ``None`` to reset defaults.

    Examples:
        ```python
        import socket
        from posthog import set_socket_options

        set_socket_options([(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)])
        ```
    """
    global _session, _flags_session, _capture_session, _socket_options
    if socket_options == _socket_options:
        return
    _socket_options = socket_options
    _session = _build_session(socket_options)
    _flags_session = _build_no_retry_session(socket_options)
    _capture_session = _build_no_retry_session(socket_options)


def enable_keep_alive() -> None:
    """
    Enable TCP keepalive for SDK HTTP connections.

    This helps prevent idle pooled connections from being dropped by network
    infrastructure. Call during initialization, before making API requests.
    Where the platform supports the corresponding socket options, it uses
    a 60 second idle time, a 60 second probe interval and 3 probes before
    timeout. Unsupported settings keep their system defaults.
    """
    set_socket_options(KEEP_ALIVE_SOCKET_OPTIONS)


def disable_connection_reuse() -> None:
    """
    Disable HTTP connection reuse for SDK requests.

    Each request will create a fresh connection. This can avoid issues with
    environments that terminate pooled connections, but adds per-request
    overhead. Call during initialization, before making API requests.
    """
    global _pooling_enabled
    _pooling_enabled = False


US_INGESTION_ENDPOINT = "https://us.i.posthog.com"
EU_INGESTION_ENDPOINT = "https://eu.i.posthog.com"
US_APP_ENDPOINT = "https://us.posthog.com"
EU_APP_ENDPOINT = "https://eu.posthog.com"
DEFAULT_HOST = US_INGESTION_ENDPOINT
USER_AGENT = "posthog-python/" + VERSION


_configure_posthog_logging()


def normalize_host(host: Optional[str]) -> str:
    """Normalize a configured host, defaulting blank values to DEFAULT_HOST."""
    normalized_host = (host or "").strip()
    if not normalized_host:
        return DEFAULT_HOST
    return normalized_host


_CLOUD_APP_HOSTS = {
    "us.i.posthog.com": US_APP_ENDPOINT,
    "us.posthog.com": US_APP_ENDPOINT,
    "app.posthog.com": US_APP_ENDPOINT,
    "eu.i.posthog.com": EU_APP_ENDPOINT,
    "eu.posthog.com": EU_APP_ENDPOINT,
}


def _json_object(body: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(body)
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _split_origin(value: str) -> Optional[SplitResult]:
    """``value`` split into its parts when it is an http or https URL with a host
    and no credentials, query or fragment, else None. A ``?`` or ``#`` with
    nothing after it counts as a query or a fragment."""
    if "?" in value or "#" in value:
        return None
    try:
        parts = urlsplit(value.strip())
        _ = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    if "@" in parts.netloc:
        return None
    return parts


def _cloud_app_host(value: str) -> Optional[str]:
    """The region's app host when ``value`` is exactly a PostHog Cloud https
    origin: no port other than 443 and no path other than a trailing slash."""
    parts = _split_origin(value)
    if (
        parts is None
        or parts.scheme != "https"
        or parts.port not in (None, 443)
        or parts.path not in ("", "/")
    ):
        return None
    return _CLOUD_APP_HOSTS.get(parts.hostname or "")


_CLOUD_INGESTION_ENDPOINTS = {
    US_APP_ENDPOINT: US_INGESTION_ENDPOINT,
    EU_APP_ENDPOINT: EU_INGESTION_ENDPOINT,
}


def determine_server_host(host: Optional[str]) -> str:
    """Determines the server host to use.

    A PostHog Cloud origin (app or ingestion host) is mapped to its region's
    canonical ingestion host, however the origin is spelled: hostnames are
    case-insensitive and ``:443`` is the default https port, so
    ``https://EU.posthog.com:443/`` maps to ``https://eu.i.posthog.com`` just
    as ``https://eu.posthog.com`` does. Anything that is not exactly a Cloud
    origin — a custom host, or a Cloud host with a path prefix, which may be a
    proxy — is returned as configured.
    """
    host_or_default = normalize_host(host)
    app_host = _cloud_app_host(host_or_default)
    if app_host is not None:
        return _CLOUD_INGESTION_ENDPOINTS[app_host]
    return host_or_default


def determine_app_host(host: Optional[str]) -> str:
    """Determines the host for app API calls. PostHog Cloud ingestion hosts don't serve them."""
    trimmed_host = remove_trailing_slash(normalize_host(host))
    return _cloud_app_host(trimmed_host) or trimmed_host


def post(
    api_key: str,
    host: Optional[str] = None,
    path: Optional[str] = None,
    *,
    timeout: float = 15,
    session: Optional[requests.Session] = None,
    **kwargs,
) -> requests.Response:
    """Post the `kwargs` to the API"""
    log = logging.getLogger("posthog")
    body = kwargs
    body["sent_at"] = datetime.now(tz=timezone.utc).isoformat()
    trimmed_host = remove_trailing_slash(normalize_host(host))
    url = trimmed_host + cast(str, path)
    body["api_key"] = api_key
    data = json.dumps(body, cls=DatetimeSerializer)
    if log.isEnabledFor(logging.DEBUG):
        log.debug(
            "making request: %s to url: %s",
            json.dumps({**body, "api_key": "[redacted]"}, cls=DatetimeSerializer),
            url,
        )
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}

    res = (session or _get_session()).post(
        url, data=data, headers=headers, timeout=timeout
    )

    if res.status_code == 200:
        log.debug("data uploaded successfully")

    return res


def _process_response(
    res: requests.Response, success_message: str, *, return_json: bool = True
) -> Union[requests.Response, Any]:
    log = logging.getLogger("posthog")
    if res.status_code == 200:
        log.debug(success_message)
        response = res.json() if return_json else res
        # Handle quota-limited feature flag responses by raising a specific error
        # NB: other services also put entries into the quotaLimited key, but right now we only care about feature flags
        # since most of the other services handle quota limiting in other places in the application.
        if (
            isinstance(response, dict)
            and "quotaLimited" in response
            and isinstance(response["quotaLimited"], list)
            and "feature_flags" in response["quotaLimited"]
        ):
            log.warning(
                "[FEATURE FLAGS] PostHog feature flags quota limited, resetting feature flag data.  Learn more about billing limits at https://posthog.com/docs/billing/limits-alerts"
            )
            raise QuotaLimitError(res.status_code, "Feature flags quota limited")
        return response
    retry_after = _response_retry_after(res)

    try:
        payload = res.json()
        log.debug("received response: %s", payload)
        raise APIError(res.status_code, payload["detail"], retry_after=retry_after)
    except (KeyError, ValueError):
        raise APIError(res.status_code, res.text, retry_after=retry_after)


def _is_connection_refused(exc: BaseException) -> bool:
    """Return True when a transport error wraps a refused connection."""
    pending: List[Any] = [exc]
    seen = set()
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ConnectionRefusedError):
            return True
        # Multi-address hosts report one error per address in an exception group.
        # Any address that failed another way keeps the failure transient.
        group = getattr(current, "exceptions", None)
        if isinstance(current, BaseException) and isinstance(group, tuple):
            if group and all(_is_connection_refused(error) for error in group):
                return True
            continue
        if isinstance(current, BaseException):
            pending.extend(current.args)
            pending.append(current.__cause__)
            # __context__ records whatever exception was being handled, which may
            # have nothing to do with this request. urllib3 1.x only links the
            # socket error to NewConnectionError that way, so follow it just there.
            if isinstance(current, NewConnectionError):
                pending.append(current.__context__)
        pending.append(getattr(current, "reason", None))
    return False


def _feature_flags_retry_delay(failed_attempt: int) -> float:
    return _FEATURE_FLAGS_RETRY_BACKOFF_SECONDS * (2**failed_attempt)


def flags(
    api_key: str,
    host: Optional[str] = None,
    *,
    timeout: float = 15,
    max_retries: int = 1,
    **kwargs,
) -> Any:
    """Post the kwargs to the flags API endpoint with bounded transient retries."""
    retries = max(0, max_retries)
    failed_attempt = 0

    while True:
        try:
            res = post(
                api_key,
                host,
                "/flags/?v=4",
                timeout=timeout,
                session=_get_flags_session(),
                **kwargs,
            )
            return _process_response(
                res, success_message="Feature flags evaluated successfully"
            )
        except (
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
        ) as exc:
            # A refused connection is not transient, so it is not retried.
            if failed_attempt >= retries or _is_connection_refused(exc):
                raise
        except APIError as exc:
            if (
                exc.status not in _FEATURE_FLAGS_RETRY_HTTP_STATUSES
                or failed_attempt >= retries
            ):
                raise
        time.sleep(_feature_flags_retry_delay(failed_attempt))
        failed_attempt += 1


def _remote_config_path(key: str) -> str:
    if key in ("", ".", ".."):
        raise ValueError("Remote config requires a non-empty, non-dot flag key")
    return f"/api/projects/@current/feature_flags/{quote(key, safe='')}/remote_config"


def _decode_remote_config_payload(data: Any) -> Any:
    """Decode the second layer of a remote config response.

    The endpoint answers with a JSON string holding the payload's JSON text, so a
    decoded string is parsed once more. A string that is not JSON is returned as is.
    """
    if not isinstance(data, str):
        return data
    try:
        return json.loads(data)
    except ValueError:
        return data


def remote_config(
    personal_api_key: str,
    project_api_key: str,
    host: Optional[str] = None,
    key: str = "",
    timeout: float = 15,
) -> Any:
    """Get remote config flag value from remote_config API endpoint"""
    response = get(
        personal_api_key,
        f"{_remote_config_path(key)}?token={project_api_key}",
        host,
        timeout,
    )
    return _decode_remote_config_payload(response.data)


def get(
    api_key: str,
    url: str,
    host: Optional[str] = None,
    timeout: Optional[float] = None,
    etag: Optional[str] = None,
) -> GetResponse:
    """
    Make a GET request with optional ETag support.

    If an etag is provided, sends If-None-Match header. Returns GetResponse with:
    - not_modified=True and data=None if server returns 304
    - not_modified=False and data=response if server returns 200
    """
    log = logging.getLogger("posthog")
    trimmed_host = remove_trailing_slash(normalize_host(host))
    full_url = trimmed_host + url
    headers = {"Authorization": "Bearer %s" % api_key, "User-Agent": USER_AGENT}

    if etag:
        headers["If-None-Match"] = etag

    res = _get_session().get(full_url, headers=headers, timeout=timeout)

    masked_url = _mask_tokens_in_url(full_url)

    # Handle 304 Not Modified
    if res.status_code == 304:
        log.debug(f"GET {masked_url} returned 304 Not Modified")
        response_etag = res.headers.get("ETag")
        return GetResponse(data=None, etag=response_etag or etag, not_modified=True)

    # Handle normal response
    data = _process_response(
        res, success_message=f"GET {masked_url} completed successfully"
    )
    response_etag = res.headers.get("ETag")
    return GetResponse(data=data, etag=response_etag, not_modified=False)


class APIError(Exception):
    def __init__(
        self, status: Union[int, str], message: str, retry_after: Optional[float] = None
    ):
        self.message = message
        self.status = status
        self.retry_after = retry_after

    def __str__(self):
        msg = "[PostHog] {0} ({1})"
        return msg.format(self.message, self.status)


class QuotaLimitError(APIError):
    pass


# Re-export requests exceptions for use in client.py
# This keeps all requests library imports centralized in this module
RequestsTimeout = requests.exceptions.Timeout
RequestsConnectionError = requests.exceptions.ConnectionError


def _replace_non_finite_floats(value: Any) -> Any:
    """Recursively replace inf/nan floats with None.

    json.dumps with the default allow_nan=True emits bare Infinity/NaN tokens,
    which are not valid JSON and get rejected by strict-parsing ingestion (and
    intermediaries). posthog-js avoids this because JSON.stringify converts
    non-finite numbers to null; this mirrors that behavior.
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {
            # A non-finite float key fails the strict encode just as a value
            # does; write it as the string json itself uses for the key.
            _non_finite_key(key): _replace_non_finite_floats(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_replace_non_finite_floats(item) for item in value]
    return value


def _non_finite_key(key: Any) -> Any:
    if isinstance(key, float) and not math.isfinite(key):
        return "NaN" if math.isnan(key) else "Infinity" if key > 0 else "-Infinity"
    return key


class DatetimeSerializer(json.JSONEncoder):
    def default(self, obj: Any):
        if isinstance(obj, (date, datetime)):
            return obj.isoformat()
        if isinstance(obj, UUID):
            return str(obj)

        return json.JSONEncoder.default(self, obj)

    def encode(self, o: Any) -> str:
        # A strict encode fails only on a non-finite float, so finite events skip the copy.
        if not self.allow_nan:
            try:
                return super().encode(o)
            except ValueError:
                pass
        return super().encode(_replace_non_finite_floats(o))


def _parse_retry_after(header_value: Optional[str]) -> Optional[float]:
    """Parse a ``Retry-After`` header (delta-seconds or HTTP-date) to seconds."""
    if not header_value:
        return None
    try:
        seconds = float(header_value)
    except (ValueError, TypeError):
        try:
            retry_at = parsedate_to_datetime(header_value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            seconds = (retry_at - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError, IndexError):
            return None
    # Clamp negative delays to 0.0 (matches emails.py and ai/evaluations/_transport.py).
    return max(0.0, seconds) if math.isfinite(seconds) else None


def _response_retry_after(res: requests.Response) -> Optional[float]:
    return _parse_retry_after(res.headers.get("Retry-After"))
