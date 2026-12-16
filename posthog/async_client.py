from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import logging
import os
import sys
import threading
import warnings
import weakref
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Union
from uuid import UUID

from typing_extensions import Unpack

from ._async_consumer import (
    _STOP,
    _AsyncConsumer,
    _AsyncLane,
    _invoke_callback,
    _report_capture_failure,
    _is_processing_event,
    _QueuedEvent,
    _run_outside_processing_event,
    _serialized_event_size,
)
from ._async_request import (
    _build_client,
    async_flags as _async_flags,
    async_remote_config as _async_remote_config,
)
from ._ai_content_removal import fit_ai_event_async, serialized_properties_size_async
from ._ai_trace_sample_rate import (
    _resolve_ai_trace_sample_rate,
    _sample_ai_trace_event,
)
from .args import (
    ID_TYPES,
    ExceptionArg,
    OptionalCaptureArgs,
    OptionalSetArgs,
    _PinnedProperties,
)
from .capture_compression import (
    CaptureCompression,
    _resolve_capture_ai_compression,
    _resolve_capture_compression,
)
from .capture_event import (
    _build_event_defaults,
    _event_options,
    _EventDefaults,
    _fill_event_defaults,
    _merge_groups,
    _resolve_event_uuid,
)
from .capture_send import _CAPTURE_AI_V1_PATH, _CAPTURE_V1_PATH
from .client import (
    MAX_DICT_SIZE as _MAX_DICT_SIZE,
    Client as _SyncClient,
    _add_context_session_id,
    _capture_flag_events,
    _context_tag_defaults,
    _explicit_distinct_id,
    _group_identify_distinct_id,
    _positive_config_value,
    add_context_tags as _add_context_tags,
    get_identity_state as _get_identity_state,
    stringify_id as _stringify_id,
)
from .contexts import (
    get_capture_exception_code_variables_context,
    get_code_variables_detect_secrets_context,
    get_code_variables_ignore_patterns_context,
    get_code_variables_mask_patterns_context,
    get_code_variables_mask_url_credentials_context,
    get_context_device_id as _get_context_device_id,
    get_context_distinct_id as _get_context_distinct_id,
    get_context_options as _get_context_options,
    get_context_session_id as _get_context_session_id,
)
from .exception_utils import (
    DEFAULT_CODE_VARIABLES_DETECT_SECRETS,
    DEFAULT_CODE_VARIABLES_IGNORE_PATTERNS,
    DEFAULT_CODE_VARIABLES_MASK_PATTERNS,
    DEFAULT_CODE_VARIABLES_MASK_URL_CREDENTIALS,
    _exception_level,
    _get_current_otel_span_properties,
    _without_reserved_exception_properties,
    exc_info_from_error,
    exception_is_already_captured,
    exceptions_from_error_tuple,
    handle_in_app,
    mark_exception_as_captured,
    try_attach_code_variables_to_frames,
)
from .consumer import AI_MAX_PROPERTIES_SIZE, MAX_MSG_SIZE
from .emails import AsyncEmails, _client_emails, _validate_options
from .feature_flags import _validate_known_absent_keys
from .feature_flag_evaluations import (
    FeatureFlagEvaluations,
    _EvaluatedFlagRecord,
    _RemoteFlagRecord,
    _FeatureFlagEvaluationsHost,
)
from .release_id import _resolve_release_id
from .request import QuotaLimitError, determine_server_host, normalize_host
from .types import FeatureFlag as _FeatureFlag
from .types import (
    FlagValue,
    _has_untyped_flag_records,
    _UNTYPED_FLAGS_RESPONSE_MESSAGE,
    normalize_flags_response,
)
from .utils import (
    SizeLimitedDict,
    _is_personal_api_key,
    _normalize_timestamp,
    _rfc3339_timestamp,
    clean,
    _drop_invalid_distinct_id,
    _drop_invalid_event_name,
    _log_before_send_bad_return,
    _log_before_send_error,
    system_context,
)
from .version import VERSION

__all__ = ["AsyncClient", "AsyncPosthog"]


class AsyncClient:
    """Asyncio-native PostHog capture client.

    ``capture()`` is a synchronous, non-blocking queue write. Use
    ``await capture_immediate()`` when the caller must wait for delivery.
    ``capture_ai()`` and ``await capture_ai_immediate()`` do the same for AI
    events, on a separate queue that posts to the AI capture endpoint.
    ``flush()``, ``join()``, and ``shutdown()`` are awaitable lifecycle methods.
    Leaving an ``async with`` block on the client calls ``shutdown()``.

    The ``capture_ai_*``, ``ai_trace_sample_rate``, ``privacy_mode`` and
    ``enable_full_ai_capture`` options work the same way as on
    :class:`posthog.Client`.
    """

    log = logging.getLogger("posthog")

    def __init__(
        self,
        project_api_key: str,
        host: Optional[str] = None,
        *,
        debug: bool = False,
        max_queue_size: int = 10000,
        send: bool = True,
        on_error=None,
        flush_at: int = 100,
        flush_interval: float = 5.0,
        max_retries: int = 3,
        timeout: float = 15,
        thread: int = 1,
        disabled: bool = False,
        disable_geoip: bool = True,
        is_server: bool = True,
        historical_migration: bool = False,
        super_properties: Optional[dict[str, Any]] = None,
        super_options: Optional[dict[str, Any]] = None,
        before_send=None,
        log_captured_exceptions: bool = False,
        project_root: Optional[str] = None,
        capture_exception_code_variables: bool = False,
        code_variables_mask_patterns=None,
        code_variables_ignore_patterns=None,
        code_variables_mask_url_credentials=None,
        code_variables_detect_secrets=None,
        in_app_modules: Optional[list[str]] = None,
        capture_compression: Optional[Union[CaptureCompression, str]] = None,
        capture_ai_compression: Optional[Union[CaptureCompression, str]] = None,
        capture_ai_max_queue_size: int = 1000,
        capture_ai_timeout: float = 30,
        capture_ai_max_event_bytes: int = AI_MAX_PROPERTIES_SIZE,
        privacy_mode: bool = False,
        enable_full_ai_capture: Optional[bool] = None,
        capture_trace_context: bool = False,
        secret_key: Optional[str] = None,
        personal_api_key: Optional[str] = None,
        feature_flags_request_timeout_seconds: float = 3,
        feature_flags_request_max_retries: int = 1,
        app_host: Optional[str] = None,
        email_request_timeout_seconds: float = 15,
        email_request_max_retries: int = 2,
        migrated_from: Optional[str] = None,
        ai_trace_sample_rate: Optional[float] = None,
    ) -> None:
        """Create an async PostHog client. Import it as ``AsyncPosthog`` from ``posthog``.

        Keep one client for your app's lifetime on one event loop. Open it with
        ``async with AsyncPosthog(...)``, or call ``await shutdown()`` on teardown.

        #### Know what to await

        Queue methods write to memory and return right away. Network reads and lifecycle calls are coroutines.

        | Call | Methods | Reach for it when |
        | --- | --- | --- |
        | Don't ``await`` | ``capture``, ``capture_ai``, ``set``, ``set_once``, ``group_identify``, ``alias``, ``capture_exception`` | Queueing events on the request path without waiting on HTTP |
        | ``await`` | ``capture_immediate``, ``capture_ai_immediate`` | A handler must confirm the upload attempt finished before returning |
        | ``await`` | ``evaluate_flags``, ``get_remote_config_payload``, ``emails.send``, ``emails.get``, ``flush``, ``shutdown``, ``join`` | Evaluating flags, sending emails, or draining queues on the event loop |

        #### The differences from ``Client``

        Shared constructor options behave the same as on ``Client(...)``, with these differences:

        - **Remote flags only.** ``secret_key`` authenticates ``get_remote_config_payload()`` and ``emails``. ``AsyncPosthog`` doesn't poll flag definitions locally, so ``enable_local_evaluation``, ``poll_interval``, ``flag_definition_cache_provider``, and ``flag_fallback_cache_url`` aren't accepted.
        - **Async callbacks.** ``before_send`` and ``on_error`` accept regular functions or ``async def`` coroutines.
        - **Shared contexts.** ``AsyncPosthog`` has no context methods. Open a context with ``posthog.new_context()``, ``posthog.scoped()``, or ``PosthogASGIMiddleware``, then call ``posthog.identify_context()`` and ``posthog.tag()`` inside it.
        - **Client-only options and methods.** ``sync_mode``, ``start_span()``, ``metrics``, ``traces``, ``enable_exception_autocapture``, ``enable_exception_autocapture_rate_limiting``, and the ``exception_autocapture_*`` rate-limit options live on sync ``Posthog`` only and raise ``TypeError`` if passed here.
        """
        if flush_at <= 0:
            raise ValueError("flush_at must be greater than zero")
        if flush_interval <= 0:
            raise ValueError("flush_interval must be greater than zero")
        capture_ai_max_queue_size = _positive_config_value(
            "capture_ai_max_queue_size", capture_ai_max_queue_size, integer=True
        )
        capture_ai_timeout = _positive_config_value(
            "capture_ai_timeout", capture_ai_timeout
        )
        capture_ai_max_event_bytes = _positive_config_value(
            "capture_ai_max_event_bytes",
            capture_ai_max_event_bytes,
            integer=True,
            maximum=AI_MAX_PROPERTIES_SIZE,
        )

        self.api_key = (project_api_key or "").strip()
        self.raw_host = normalize_host(host)
        self.host = determine_server_host(host)
        self.debug = debug
        self.send = send
        self.on_error = on_error
        self.max_retries = max(0, max_retries)
        self.timeout = timeout
        self.disabled = (
            disabled or not self.api_key or _is_personal_api_key(self.api_key)
        )
        self.disable_geoip = disable_geoip
        self.is_server = is_server
        self.historical_migration = historical_migration
        self.super_properties = super_properties
        self.super_options = super_options
        self._release_id = _resolve_release_id()
        self.capture_compression = _resolve_capture_compression(capture_compression)
        self.capture_ai_compression = _resolve_capture_ai_compression(
            capture_ai_compression
        )
        self.capture_trace_context = capture_trace_context
        self.privacy_mode = privacy_mode
        self.enable_full_ai_capture = enable_full_ai_capture is True
        # Unset (None) and an explicit False differ only for the OpenTelemetry
        # exporters, which keep sending media by default and remove it only on an
        # explicit False. Temporary: goes when every SDK flips the default together.
        self._enable_full_ai_capture_explicit: Optional[bool] = enable_full_ai_capture
        if personal_api_key is not None and secret_key is None:
            warnings.warn(
                "`personal_api_key` is deprecated; use `secret_key` instead.",
                DeprecationWarning,
                stacklevel=2,
            )
        elif personal_api_key is not None and secret_key is not None:
            self.log.warning(
                "[FEATURE FLAGS] Both secret_key and personal_api_key were provided; "
                "using secret_key."
            )
        resolved_secret_key = secret_key if secret_key is not None else personal_api_key
        self.secret_key = (
            resolved_secret_key.strip()
            if isinstance(resolved_secret_key, str)
            else resolved_secret_key
        ) or None
        self.personal_api_key = self.secret_key
        _validate_options(
            email_request_timeout_seconds, email_request_max_retries, migrated_from
        )
        self.app_host = app_host
        self.email_request_timeout_seconds = email_request_timeout_seconds
        self.email_request_max_retries = email_request_max_retries
        self.migrated_from = migrated_from
        self.feature_flags_request_timeout_seconds = (
            feature_flags_request_timeout_seconds
        )
        self.feature_flags_request_max_retries = max(
            0, feature_flags_request_max_retries
        )
        self.distinct_ids_feature_flags_reported = SizeLimitedDict(_MAX_DICT_SIZE, set)
        # $experiment_exposure dedupe, kept apart from $feature_flag_called's so that a
        # reported call never suppresses its exposure. Same bound and eviction.
        self._experiment_exposures_reported = SizeLimitedDict(_MAX_DICT_SIZE, set)
        self._feature_flag_evaluations_host_cache: Optional[
            _FeatureFlagEvaluationsHost
        ] = None
        self.log_captured_exceptions = log_captured_exceptions
        self.capture_exception_code_variables = capture_exception_code_variables
        self.code_variables_mask_patterns = (
            code_variables_mask_patterns
            if code_variables_mask_patterns is not None
            else DEFAULT_CODE_VARIABLES_MASK_PATTERNS
        )
        self.code_variables_ignore_patterns = (
            code_variables_ignore_patterns
            if code_variables_ignore_patterns is not None
            else DEFAULT_CODE_VARIABLES_IGNORE_PATTERNS
        )
        self.code_variables_mask_url_credentials = (
            code_variables_mask_url_credentials
            if code_variables_mask_url_credentials is not None
            else DEFAULT_CODE_VARIABLES_MASK_URL_CREDENTIALS
        )
        self.code_variables_detect_secrets = (
            code_variables_detect_secrets
            if code_variables_detect_secrets is not None
            else DEFAULT_CODE_VARIABLES_DETECT_SECRETS
        )
        self.in_app_modules = in_app_modules
        self.ai_trace_sample_rate = _resolve_ai_trace_sample_rate(
            ai_trace_sample_rate, self.log
        )
        self.project_root = project_root
        if self.project_root is None:
            try:
                self.project_root = os.getcwd()
            except Exception:
                self.project_root = None

        if before_send is not None and not callable(before_send):
            self.log.warning("before_send is not callable, it will be ignored")
            before_send = None
        self.before_send = before_send

        if debug:
            logging.basicConfig()
            self.log.setLevel(logging.DEBUG)
        else:
            self.log.setLevel(logging.WARNING)
        # Whether this client has logged that /flags sent records without typed values.
        self._logged_untyped_flags_response = False

        if not self.api_key:
            self.log.error(
                "api_key is empty after trimming whitespace; check your project API key"
            )
        elif _is_personal_api_key(self.api_key):
            self.log.error(
                "api_key is a personal API key (phx_...), not a project API key; "
                "PostHog is disabled. Use the project API key (phc_...)."
            )

        self._analytics_lane = _AsyncLane(
            name="analytics",
            max_queue_size=max_queue_size,
            endpoint=_CAPTURE_V1_PATH,
            max_msg_size=MAX_MSG_SIZE,
            timeout=timeout,
            capture_compression=self.capture_compression,
        )
        # AI events post to their own endpoint, so multi-MB events stay off the
        # analytics endpoint's smaller caps. Its workers start on the first AI
        # event, so clients that never send one pay nothing.
        self._ai_lane = _AsyncLane(
            name="ai",
            max_queue_size=capture_ai_max_queue_size,
            endpoint=_CAPTURE_AI_V1_PATH,
            max_msg_size=capture_ai_max_event_bytes,
            timeout=capture_ai_timeout,
            capture_compression=self.capture_ai_compression,
        )
        self._lanes = (self._analytics_lane, self._ai_lane)
        self._worker_count = max(1, thread)
        self._flush_at = flush_at
        self._flush_interval = flush_interval
        self._immediate_callers: dict[asyncio.Task[Any], int] = {}
        self._inflight_operations: set[asyncio.Future[None]] = set()
        self._http_client: Optional[Any] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._loop_thread_id: Optional[int] = None
        self._accepting = True
        self._closed = False
        self._shutdown_lock = asyncio.Lock()
        self._deferred_lifecycle_tasks: set[asyncio.Task[Any]] = set()
        self._duplicate_client_registry_key: Optional[tuple[str, str]] = None
        self._register_duplicate_client()

    _emails: Optional[AsyncEmails] = None

    @property
    def emails(self) -> AsyncEmails:
        """
        Send transactional email from PostHog templates or inline code, and read
        delivery status with ``get``.

        - **Requirements.** Needs ``posthog[async]`` and a ``secret_key`` project secret API key with the ``transactional_email:write`` scope.
        - **Routing.** Sends go to ``app_host``, or to the PostHog Cloud app host of ``host``. For any other ``host``, set ``app_host``, or each call raises ``EmailError`` with ``code`` ``missing_app_host``.
        - **Retries and timeouts.** Configured by ``email_request_timeout_seconds`` and ``email_request_max_retries``. ``Emails`` lists the errors a send retries and the backoff.
        - **Fields.** Takes the same fields as ``Emails.send``, including ``headers`` and ``tags`` on sends from code from SDK 8.10.0.
        - **Lifecycle.** A disabled or shut-down client sends nothing. See ``posthog.emails`` for full setup.

        Examples:
            ```python
            await client.emails.send(
                to="user@example.com",
                template_id="0190f6d2-7c1e-7b3a-9f5e-1c2d3e4f5a6b",
                distinct_id="user_123",
            )
            ```
        """
        if self._emails is None:
            self._emails = _client_emails(
                AsyncEmails,
                self.secret_key,
                self.host,
                lambda: self.disabled,
                self._admit_email_send,
                app_host=self.app_host,
                timeout=self.email_request_timeout_seconds,
                max_retries=self.email_request_max_retries,
                migrated_from=self.migrated_from,
            )
        return self._emails

    def _admit_email_send(self) -> Optional[Callable[[], None]]:
        # Shutdown waits for in-flight operations before it closes the email transport.
        if not self._accepting or self._closed:
            return None
        completion = self._start_inflight_operation()
        return lambda: self._finish_inflight_operation(completion)

    async def __aenter__(self) -> AsyncClient:
        self._ensure_workers_started(self._analytics_lane)
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        await self.shutdown()
        return False

    def _register_duplicate_client(self) -> None:
        if self.disabled or not self.send or not self.api_key:
            return

        registry_key = (self.api_key, self.host)
        should_warn = False
        with _SyncClient._client_registry_lock:
            clients = _SyncClient._client_registry.setdefault(
                registry_key, weakref.WeakSet()
            )
            has_existing_client = len(clients) > 0
            clients.add(self)
            self._duplicate_client_registry_key = registry_key
            if (
                has_existing_client
                and registry_key not in _SyncClient._duplicate_client_warnings
            ):
                _SyncClient._duplicate_client_warnings.add(registry_key)
                should_warn = True

        if should_warn:
            self.log.warning(
                "Multiple active PostHog clients detected for the same project API key "
                "and host. Reuse one client per application when possible."
            )

    def _unregister_duplicate_client(self) -> None:
        registry_key = self._duplicate_client_registry_key
        if registry_key is None:
            return
        with _SyncClient._client_registry_lock:
            clients = _SyncClient._client_registry.get(registry_key)
            if clients is not None:
                clients.discard(self)
                if not clients:
                    del _SyncClient._client_registry[registry_key]
                    _SyncClient._duplicate_client_warnings.discard(registry_key)
        self._duplicate_client_registry_key = None

    def _bind_loop(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
            self._loop_thread_id = threading.get_ident()
        elif self._loop is not loop:
            raise RuntimeError("AsyncClient cannot be shared across event loops")
        return loop

    def _get_http_client(self):
        self._bind_loop()
        if self._http_client is None:
            self._http_client = _build_client(self.host)
        return self._http_client

    def _new_consumer(self, lane: _AsyncLane) -> _AsyncConsumer:
        return _AsyncConsumer(
            lane.queue,
            self.api_key,
            host=self.host,
            on_error=self.on_error,
            process_event=self._process_event,
            flush_at=self._flush_at,
            flush_interval=self._flush_interval,
            retries=self.max_retries,
            timeout=lane.timeout,
            historical_migration=self.historical_migration,
            capture_compression=lane.capture_compression,
            endpoint=lane.endpoint,
            max_msg_size=lane.max_msg_size,
        )

    def _ensure_workers_started(self, lane: _AsyncLane) -> None:
        if self.disabled or not self.send or self._closed or lane.worker_tasks:
            return
        self._bind_loop()
        for _ in range(self._worker_count):
            consumer = self._new_consumer(lane)
            lane.consumers.append(consumer)
            lane.worker_tasks.append(asyncio.create_task(consumer.run()))

    def _all_worker_tasks(self) -> list[asyncio.Task[None]]:
        return [task for lane in self._lanes for task in lane.worker_tasks]

    def _enqueue_prepared_event(
        self, prepared: dict[str, Any], lane: _AsyncLane, defaults: _EventDefaults
    ) -> bool:
        if not self._accepting or self._closed:
            return False
        # Shallow copy, as 7.x merged super_properties into a new dict at capture.
        defaults = replace(
            defaults,
            property_layers=tuple(dict(layer) for layer in defaults.property_layers),
            option_layers=tuple(dict(layer) for layer in defaults.option_layers),
        )
        queued_event = _QueuedEvent(prepared, contextvars.copy_context(), defaults)
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if self._loop is None:
            if running_loop is not None:
                self._ensure_workers_started(lane)
            lane.queue.put_nowait(queued_event)
            return True

        if running_loop is self._loop:
            self._ensure_workers_started(lane)
            lane.queue.put_nowait(queued_event)
            return True
        if running_loop is not None:
            raise RuntimeError("AsyncClient cannot be shared across event loops")
        if self._loop_thread_id == threading.get_ident() or not self._loop.is_running():
            raise RuntimeError("AsyncClient event loop is not running")

        admitted: concurrent.futures.Future[bool] = concurrent.futures.Future()

        def enqueue_on_bound_loop() -> None:
            try:
                if not self._accepting or self._closed:
                    admitted.set_result(False)
                    return
                self._ensure_workers_started(lane)
                lane.queue.put_nowait(queued_event)
            except BaseException as error:
                admitted.set_exception(error)
            else:
                admitted.set_result(True)

        self._loop.call_soon_threadsafe(enqueue_on_bound_loop)
        return admitted.result()

    def _normalize_uuid(self, msg: dict[str, Any]) -> str:
        normalized = _resolve_event_uuid(msg.pop("uuid", None))
        msg["uuid"] = normalized
        return normalized

    def _prepare_event(
        self,
        msg: dict[str, Any],
        property_allowlist=None,
        pinned_properties=None,
        defaults: Optional[_EventDefaults] = None,
    ) -> tuple[Optional[dict[str, Any]], Optional[str]]:
        if self.disabled or not self._accepting:
            return None, None

        timestamp = msg.get("timestamp")
        if timestamp is None:
            timestamp = datetime.now(tz=timezone.utc)
        try:
            msg["timestamp"] = _normalize_timestamp(timestamp)
        except ValueError:
            self.log.warning(
                "Invalid timestamp; it must be a datetime or an ISO 8601 string. "
                "Falling back to the current UTC time."
            )
            msg["timestamp"] = _rfc3339_timestamp(datetime.now(tz=timezone.utc))

        sent_uuid = self._normalize_uuid(msg)
        msg.setdefault("properties", {})

        msg["options"] = msg.get("options") or {}
        if property_allowlist is not None:
            msg["properties"] = {
                key: value
                for key, value in msg["properties"].items()
                if key in property_allowlist
            }

        msg["distinct_id"] = _stringify_id(msg.get("distinct_id"))
        cleaned = clean(msg)
        if not _sample_ai_trace_event(
            cleaned, self.ai_trace_sample_rate, self.log, defaults
        ):
            return None, None
        return cleaned, sent_uuid

    async def _process_event(
        self, msg: dict[str, Any], defaults: Optional[_EventDefaults]
    ) -> Optional[dict[str, Any]]:
        _fill_event_defaults(msg, defaults)
        processed = await self._run_before_send(msg)
        if (
            processed is None
            or _drop_invalid_event_name(self.log, processed)
            or _drop_invalid_distinct_id(self.log, processed)
        ):
            return None
        return processed

    async def _run_before_send(self, msg: dict[str, Any]) -> Optional[dict[str, Any]]:
        if self.before_send is None:
            return msg

        original_uuid = msg["uuid"]
        event_name = msg.get("event")
        try:
            result = await _invoke_callback(self.before_send, msg)
            if result is None:
                self.log.debug("event dropped by before_send callback")
                return None
            if not isinstance(result, dict):
                _log_before_send_bad_return(self.log, event_name, result)
                return None
            processed = clean(result)
            processed["uuid"] = original_uuid
            return processed
        except Exception as error:
            _log_before_send_error(self.log, event_name, error)
            return None

    def _event_defaults(
        self,
        context_properties: Optional[dict[str, Any]] = None,
        context_options: Optional[dict[str, Any]] = None,
        personless: bool = False,
        property_allowlist=None,
        disable_geoip: Optional[bool] = None,
        system_properties: Optional[dict[str, Any]] = None,
        flag_properties: Optional[dict[str, Any]] = None,
        trace_properties: Optional[dict[str, Any]] = None,
        pinned_properties: Optional[_PinnedProperties] = None,
    ) -> _EventDefaults:
        return _build_event_defaults(
            super_properties=self.super_properties,
            super_options=self.super_options,
            release_id=self._release_id,
            context_properties=context_properties,
            context_options=context_options,
            personless=personless,
            property_allowlist=property_allowlist,
            is_server=self.is_server,
            disable_geoip=self.disable_geoip,
            call_disable_geoip=disable_geoip,
            system_properties=system_properties,
            flag_properties=flag_properties,
            trace_properties=trace_properties,
            library_id="posthog-python",
            library_version=VERSION,
            pinned_properties=pinned_properties,
        )

    def _build_capture_event(
        self, event: str, kwargs: OptionalCaptureArgs
    ) -> tuple[dict[str, Any], Any, _EventDefaults]:
        properties = dict(kwargs.get("properties") or {})
        properties = _add_context_session_id(properties)

        distinct_id, personless = _get_identity_state(kwargs.get("distinct_id"))
        groups = kwargs.get("groups")
        if groups:
            _merge_groups(properties, groups)

        flags_snapshot = kwargs.get("flags")
        send_feature_flags = kwargs.get("send_feature_flags")
        flag_properties = None
        if flags_snapshot is not None:
            flag_properties = flags_snapshot._get_event_properties()
        elif send_feature_flags:
            warnings.warn(
                "AsyncClient does not support deprecated send_feature_flags. Pass a "
                "flags snapshot from evaluate_flags() instead.",
                DeprecationWarning,
                stacklevel=3,
            )

        return (
            {
                "properties": properties,
                "timestamp": kwargs.get("timestamp"),
                "distinct_id": distinct_id,
                "event": event,
                "uuid": kwargs.get("uuid"),
                "options": _event_options(kwargs.get("options")),
            },
            kwargs.get("_property_allowlist"),
            self._event_defaults(
                context_properties=_context_tag_defaults(),
                context_options=_get_context_options(),
                personless=personless,
                property_allowlist=kwargs.get("_property_allowlist"),
                disable_geoip=kwargs.get("disable_geoip"),
                system_properties=system_context(),
                flag_properties=flag_properties,
                pinned_properties=kwargs.get("_pinned_properties"),
                trace_properties=(
                    _get_current_otel_span_properties()
                    if self.capture_trace_context
                    or kwargs.get("_capture_trace_context")
                    else None
                ),
            ),
        )

    def capture(
        self, event: str, **kwargs: Unpack[OptionalCaptureArgs]
    ) -> Optional[str]:
        """Queue an event without blocking for network delivery.

        Don't ``await`` this method. Call ``await capture_immediate()`` to wait for
        delivery, or see ``Client.capture`` for parameter rules.
        """
        return self._capture(event, self._analytics_lane, kwargs)

    def capture_ai(
        self, event: str, **kwargs: Unpack[OptionalCaptureArgs]
    ) -> Optional[str]:
        """Queue an AI event for the AI capture endpoint without blocking.

        Takes the same arguments and returns the same value as ``capture()``:
        the event UUID, or None when the event was not admitted (disabled or
        shut-down client, full queue, or dropped by ``ai_trace_sample_rate``).
        ``before_send`` runs asynchronously in the background consumer worker;
        use ``capture_ai_immediate()`` if you need ``before_send`` drops
        reflected in the return value. The event uses a separate queue with a
        larger per-event size cap. The payload is sent as given, with one
        exception: an event over ``capture_ai_max_event_bytes`` is sent without
        ``$ai_input``,
        ``$ai_output``, ``$ai_output_choices``, ``$ai_input_state``,
        ``$ai_output_state`` and ``$ai_tools``, and with
        ``$ai_content_removal_reason="event_too_large"`` and
        ``$ai_event_bytes_before_removal`` added. It is dropped with an error
        log if it is still too large.
        """
        self._log_non_ai_event(event)
        return self._capture(event, self._ai_lane, kwargs)

    def _log_non_ai_event(self, event: str) -> None:
        if isinstance(event, str) and not event.startswith("$ai_"):
            self.log.debug(
                "capture_ai called with non-AI event name %r; routing it to the AI endpoint anyway.",
                event,
            )

    def _capture(
        self, event: str, lane: _AsyncLane, kwargs: OptionalCaptureArgs
    ) -> Optional[str]:
        try:
            msg, property_allowlist, defaults = self._build_capture_event(event, kwargs)
            prepared, sent_uuid = self._prepare_event(
                msg, property_allowlist, defaults=defaults
            )
            if prepared is None or sent_uuid is None:
                return None
            if not self.send:
                return sent_uuid

            if not self._enqueue_prepared_event(prepared, lane, defaults):
                return None
            self.log.debug("queued async event %s", event)
            return sent_uuid
        except asyncio.QueueFull:
            self.log.warning("PostHog async %s capture queue is full", lane.name)
            return None
        except Exception as error:
            if self.debug:
                raise
            self.log.exception("Error in async capture: %s", error)
            return None

    def _start_inflight_operation(self) -> asyncio.Future[None]:
        completion: asyncio.Future[None] = self._bind_loop().create_future()
        self._inflight_operations.add(completion)
        return completion

    def _finish_inflight_operation(self, completion: asyncio.Future[None]) -> None:
        if not completion.done():
            completion.set_result(None)
        self._inflight_operations.discard(completion)

    async def capture_immediate(
        self, event: str, **kwargs: Unpack[OptionalCaptureArgs]
    ) -> Optional[str]:
        """Capture one event and wait until its delivery attempt completes."""
        return await self._capture_immediate(event, self._analytics_lane, kwargs)

    async def capture_ai_immediate(
        self, event: str, **kwargs: Unpack[OptionalCaptureArgs]
    ) -> Optional[str]:
        """Capture one AI event and wait until its delivery attempt completes.

        Uses the AI capture endpoint and the ``capture_ai_*`` settings.
        Returns the event UUID, or None when dropped by
        ``ai_trace_sample_rate`` or ``before_send``.
        """
        self._log_non_ai_event(event)
        return await self._capture_immediate(event, self._ai_lane, kwargs)

    async def _capture_immediate(
        self, event: str, lane: _AsyncLane, kwargs: OptionalCaptureArgs
    ) -> Optional[str]:
        current = asyncio.current_task()
        if current is None:  # pragma: no cover - async functions always have a task
            return None
        if not self._accepting:
            return None
        completion = self._start_inflight_operation()
        self._immediate_callers[current] = self._immediate_callers.get(current, 0) + 1
        error_batch: list[dict[str, Any]] = []
        try:
            msg, property_allowlist, defaults = self._build_capture_event(event, kwargs)
            prepared, sent_uuid = self._prepare_event(
                msg, property_allowlist, defaults=defaults
            )
            if prepared is None or sent_uuid is None:
                return None
            processed = await self._process_event(prepared, defaults)
            if processed is None:
                return None
            error_batch = [processed]
            if not self.send:
                return sent_uuid
            ai_event = lane.endpoint == _CAPTURE_AI_V1_PATH
            try:
                capped_size = await (
                    serialized_properties_size_async(processed)
                    if ai_event
                    else _serialized_event_size(processed)
                )
            except Exception:
                self.log.error(
                    "unable to serialize immediate event for sizing, dropping"
                )
                return None
            if ai_event and capped_size > lane.max_msg_size:
                fitted = await fit_ai_event_async(
                    processed, capped_size, lane.max_msg_size, self.log
                )
                if fitted is not None:
                    processed, capped_size = fitted
                    error_batch = [processed]
            if capped_size > lane.max_msg_size:
                self.log.error(
                    "Event %s (%d bytes) exceeds the %dKiB limit for %s, dropping.",
                    processed.get("event"),
                    capped_size,
                    lane.max_msg_size // 1024,
                    lane.endpoint,
                )
                return None

            consumer = self._new_consumer(lane)
            await consumer.request(error_batch)
            return sent_uuid
        except Exception as error:
            await _report_capture_failure(
                self.on_error, self.log, error, error_batch, lane.endpoint
            )
            if self.debug:
                raise
            return None
        finally:
            remaining_calls = self._immediate_callers[current] - 1
            if remaining_calls:
                self._immediate_callers[current] = remaining_calls
            else:
                del self._immediate_callers[current]
            self._finish_inflight_operation(completion)

    def _build_person_properties_event(
        self, event: str, property_key: str, kwargs: OptionalSetArgs
    ) -> Optional[dict[str, Any]]:
        properties = _add_context_tags(kwargs.get("properties") or {})
        distinct_id, personless = _get_identity_state(kwargs.get("distinct_id"))
        if personless or not properties:
            return None
        return {
            "timestamp": kwargs.get("timestamp"),
            "distinct_id": distinct_id,
            property_key: properties,
            "event": event,
            "uuid": kwargs.get("uuid"),
            "options": _event_options(kwargs.get("options")),
        }

    def set(self, **kwargs: Unpack[OptionalSetArgs]) -> Optional[str]:
        """Queue a ``$set`` event to overwrite person properties.

        Don't ``await`` this method, which uses ``identify_context()`` when
        ``distinct_id`` is omitted and folds active tags into ``$set``. Without a
        distinct ID (explicit or from ``identify_context()``), it sends nothing
        and returns ``None``.
        """
        try:
            msg = self._build_person_properties_event("$set", "$set", kwargs)
            if msg is None:
                return None
            return self._enqueue_built_event(
                msg, kwargs.get("disable_geoip"), _get_context_options()
            )
        except Exception as error:
            if self.debug:
                raise
            self.log.exception("Error in async set: %s", error)
            return None

    def set_once(self, **kwargs: Unpack[OptionalSetArgs]) -> Optional[str]:
        """Queue a ``$set_once`` event to set person properties only when unset.

        Don't ``await`` this method. It follows the same context and tag rules as
        ``set()`` without overwriting existing values.
        """
        try:
            msg = self._build_person_properties_event("$set_once", "$set_once", kwargs)
            if msg is None:
                return None
            return self._enqueue_built_event(
                msg, kwargs.get("disable_geoip"), _get_context_options()
            )
        except Exception as error:
            if self.debug:
                raise
            self.log.exception("Error in async set_once: %s", error)
            return None

    def group_identify(
        self,
        group_type: str,
        group_key: str,
        properties: Optional[Dict[str, Any]] = None,
        timestamp: Optional[Union[datetime, str]] = None,
        uuid: Optional[Union[str, UUID]] = None,
        disable_geoip: Optional[bool] = None,
        distinct_id: Optional[ID_TYPES] = None,
        options: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """Queue a ``$groupidentify`` event to update group properties.

        Don't ``await`` this method, which requires the Group Analytics add-on. Pass
        ``name`` in ``properties`` for the UI display name, and pass ``groups`` on
        ``capture()`` to link events.
        """
        try:
            if not _stringify_id(group_type):
                self.log.warning(
                    "group_identify() called without a group_type, dropping event"
                )
                return None
            if not _stringify_id(group_key):
                self.log.warning(
                    "group_identify() called without a group_key, dropping event"
                )
                return None

            resolved_distinct_id = _group_identify_distinct_id(
                distinct_id, group_type, group_key
            )
            msg: dict[str, Any] = {
                "event": "$groupidentify",
                "properties": {
                    "$group_type": group_type,
                    "$group_key": group_key,
                    "$group_set": properties or {},
                },
                "distinct_id": resolved_distinct_id,
                "timestamp": timestamp,
                "uuid": uuid,
                "options": _event_options(options),
            }
            # No context session: this event's distinct id is not the session's
            # user, and a session takes the person of its latest event.
            return self._enqueue_built_event(
                msg,
                disable_geoip,
                _get_context_options(),
                context_properties=_context_tag_defaults(),
            )
        except Exception as error:
            if self.debug:
                raise
            self.log.exception("Error in async group_identify: %s", error)
            return None

    def alias(
        self,
        previous_id: ID_TYPES,
        distinct_id: Optional[str],
        timestamp: Optional[Union[datetime, str]] = None,
        uuid: Optional[str] = None,
        disable_geoip: Optional[bool] = None,
        options: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """Queue a ``$create_alias`` event linking ``previous_id`` to ``distinct_id``.

        Don't ``await`` this method. Neither ID falls back to ``identify_context()``,
        and you shouldn't alias users to a shared placeholder like ``"anonymous"``.
        """
        try:
            resolved_previous_id = _stringify_id(previous_id)
            if not resolved_previous_id:
                self.log.warning("alias() called without a previous_id, dropping event")
                return None
            # The alias target always comes from the caller: a context id can
            # come from a client-controlled request header.
            resolved_distinct_id = _explicit_distinct_id(distinct_id)
            if not resolved_distinct_id:
                self.log.warning("alias() called without a distinct_id, dropping event")
                return None
            msg: dict[str, Any] = {
                "properties": {
                    "distinct_id": resolved_previous_id,
                    "alias": resolved_distinct_id,
                },
                "timestamp": timestamp,
                "event": "$create_alias",
                "distinct_id": resolved_previous_id,
                "uuid": uuid,
                "options": _event_options(options),
            }
            session_id = _get_context_session_id()
            if session_id:
                msg["properties"]["$session_id"] = str(session_id)
            return self._enqueue_built_event(
                msg,
                disable_geoip,
                _get_context_options(),
                context_properties=_context_tag_defaults(),
            )
        except Exception as error:
            if self.debug:
                raise
            self.log.exception("Error in async alias: %s", error)
            return None

    def _enqueue_built_event(
        self,
        msg: dict[str, Any],
        disable_geoip: Optional[bool],
        context_options: Optional[dict[str, Any]] = None,
        context_properties: Optional[dict[str, Any]] = None,
    ) -> Optional[str]:
        prepared, sent_uuid = self._prepare_event(msg)
        if prepared is None or sent_uuid is None:
            return None
        if not self.send:
            return sent_uuid
        defaults = self._event_defaults(
            context_properties=context_properties,
            context_options=context_options,
            disable_geoip=disable_geoip,
        )
        if not self._enqueue_prepared_event(prepared, self._analytics_lane, defaults):
            return None
        return sent_uuid

    def capture_exception(
        self,
        exception: Optional[ExceptionArg] = None,
        *,
        level: Optional[str] = None,
        **kwargs: Unpack[OptionalCaptureArgs],
    ) -> Optional[str]:
        """Capture an exception. This method never raises, including in debug mode.

        ``level`` sets ``$exception_level`` and defaults to ``"error"``. An unknown
        value counts as unset. Reserved exception properties in ``properties``,
        such as ``$exception_list`` and ``$exception_level``, are ignored.

        When OpenTelemetry is installed and a valid span is active, its trace and
        span IDs are added as ``$trace_id`` and ``$span_id`` event properties,
        unless the event, a context tag or ``super_properties`` sets either one.
        """
        try:
            if exception is not None and exception_is_already_captured(exception):
                self.log.debug("Exception already captured, skipping")
                return None
            exc_info = (
                exc_info_from_error(exception)
                if exception is not None
                else sys.exc_info()
            )
            if exc_info is None or exc_info == (None, None, None):
                self.log.warning("No exception information available")
                return None

            if exception is None and exception_is_already_captured(exc_info):
                self.log.debug("Exception already captured, skipping")
                return None

            exceptions = exceptions_from_error_tuple(exc_info)
            event = handle_in_app(
                {"exception": {"values": exceptions}},
                in_app_include=self.in_app_modules,
                project_root=self.project_root,
            )
            exceptions = event["exception"]["values"]
            properties = {
                **_without_reserved_exception_properties(kwargs.get("properties")),
                "$exception_list": exceptions,
                "$exception_level": _exception_level(None, level),
            }
            context_enabled = get_capture_exception_code_variables_context()
            context_mask = get_code_variables_mask_patterns_context()
            context_ignore = get_code_variables_ignore_patterns_context()
            context_mask_url_credentials = (
                get_code_variables_mask_url_credentials_context()
            )
            context_detect_secrets = get_code_variables_detect_secrets_context()
            enabled = (
                context_enabled
                if context_enabled is not None
                else self.capture_exception_code_variables
            )
            if enabled:
                try_attach_code_variables_to_frames(
                    exceptions,
                    exc_info,
                    mask_patterns=(
                        context_mask
                        if context_mask is not None
                        else self.code_variables_mask_patterns
                    ),
                    ignore_patterns=(
                        context_ignore
                        if context_ignore is not None
                        else self.code_variables_ignore_patterns
                    ),
                    mask_url_credentials=(
                        context_mask_url_credentials
                        if context_mask_url_credentials is not None
                        else self.code_variables_mask_url_credentials
                    ),
                    detect_secrets=(
                        context_detect_secrets
                        if context_detect_secrets is not None
                        else self.code_variables_detect_secrets
                    ),
                )
            if self.log_captured_exceptions:
                self.log.exception(exception, extra=kwargs)

            result = self.capture(
                "$exception",
                distinct_id=kwargs.get("distinct_id"),
                properties=properties,
                timestamp=kwargs.get("timestamp"),
                uuid=kwargs.get("uuid"),
                groups=kwargs.get("groups"),
                flags=kwargs.get("flags"),
                disable_geoip=kwargs.get("disable_geoip"),
                options=kwargs.get("options"),
                _capture_trace_context=True,
            )
            # Mark the exception as captured to prevent duplicate captures,
            # including one taken from sys.exc_info()
            if result is not None:
                mark_exception_as_captured(exc_info, result)
            return result
        except Exception as error:
            self.log.exception("Failed to capture exception: %s", error)
            return None

    def _get_feature_flag_evaluations_host(self) -> _FeatureFlagEvaluationsHost:
        if self._feature_flag_evaluations_host_cache is None:
            self._feature_flag_evaluations_host_cache = _FeatureFlagEvaluationsHost(
                capture_flag_called_event_if_needed=self._capture_feature_flag_called_if_needed,
                log_warning=lambda message: self.log.warning(message),
            )
        return self._feature_flag_evaluations_host_cache

    async def _get_flags_decision(
        self,
        distinct_id: ID_TYPES,
        *,
        groups: Optional[Mapping[str, Union[str, int]]] = None,
        person_properties: Optional[Dict[str, Any]] = None,
        group_properties: Optional[Dict[str, Dict[str, Any]]] = None,
        disable_geoip: Optional[bool] = None,
        flag_keys: Optional[list[str]] = None,
        device_id: Optional[str] = None,
        person_property_keys_known_absent: Optional[list[str]] = None,
        group_property_keys_known_absent: Optional[dict[str, list[str]]] = None,
    ):
        if disable_geoip is None:
            disable_geoip = self.disable_geoip
        request_data: dict[str, Any] = {
            "distinct_id": distinct_id,
            "groups": dict(groups) if groups is not None else {},
            "person_properties": person_properties or {},
            "group_properties": group_properties or {},
            "geoip_disable": disable_geoip,
            "device_id": device_id,
        }
        if flag_keys:
            request_data["flag_keys_to_evaluate"] = flag_keys
        if person_property_keys_known_absent:
            request_data["person_property_keys_known_absent"] = (
                person_property_keys_known_absent
            )
        if group_property_keys_known_absent:
            request_data["group_property_keys_known_absent"] = (
                group_property_keys_known_absent
            )
        response = await _async_flags(
            self.api_key,
            self.host,
            timeout=self.feature_flags_request_timeout_seconds,
            max_retries=self.feature_flags_request_max_retries,
            client=self._get_http_client(),
            **request_data,
        )
        if not self._logged_untyped_flags_response and _has_untyped_flag_records(
            response
        ):
            self._logged_untyped_flags_response = True
            self.log.info(_UNTYPED_FLAGS_RESPONSE_MESSAGE)
        return normalize_flags_response(response)

    async def evaluate_flags(
        self,
        distinct_id: Optional[ID_TYPES] = None,
        *,
        groups: Optional[Mapping[str, Union[str, int]]] = None,
        person_properties: Optional[Dict[str, Any]] = None,
        group_properties: Optional[Dict[str, Dict[str, Any]]] = None,
        disable_geoip: Optional[bool] = None,
        flag_keys: Optional[list[str]] = None,
        device_id: Optional[str] = None,
        person_property_keys_known_absent: Optional[Iterable[str]] = None,
        group_property_keys_known_absent: Optional[Mapping[str, Iterable[str]]] = None,
    ) -> FeatureFlagEvaluations:
        """Evaluate flags remotely without blocking the event loop.

        The returned snapshot has synchronous in-memory accessors. Pass it to
        ``capture(flags=...)`` to attach the exact values used for branching.
        This client does not evaluate flags locally, so the snapshot's
        ``unresolved_flags`` is always empty.

        ``person_property_keys_known_absent`` and ``group_property_keys_known_absent``
        (keyed by group type) list property keys the caller knows are absent. They
        are sent to ``/flags``, which treats each listed key as absent even when a
        value is supplied for it. Each list holds at most 1000 keys, counting
        duplicates; a longer list raises ``ValueError`` and no request is sent.
        """
        host = self._get_feature_flag_evaluations_host()
        person_keys_known_absent, group_keys_known_absent = _validate_known_absent_keys(
            person_property_keys_known_absent, group_property_keys_known_absent
        )
        if distinct_id is None:
            distinct_id = _get_context_distinct_id()
        if device_id is None:
            device_id = _get_context_device_id()
        if distinct_id is None or distinct_id == "" or self.disabled:
            return FeatureFlagEvaluations(host=host, distinct_id="", flags={})

        resolved_groups = groups or {}
        if flag_keys == []:
            return FeatureFlagEvaluations(
                host=host,
                distinct_id=str(distinct_id),
                flags={},
                groups=resolved_groups,
                disable_geoip=disable_geoip,
            )

        records: dict[str, _EvaluatedFlagRecord] = {}
        request_id: Optional[str] = None
        evaluated_at: Optional[int] = None
        errors_while_computing = False
        quota_limited = False
        minimal_flag_called_events = False
        requested_keys = set(flag_keys) if flag_keys else None
        if not self._accepting:
            return FeatureFlagEvaluations(
                host=host,
                distinct_id=str(distinct_id),
                flags={},
                groups=resolved_groups,
                disable_geoip=disable_geoip,
            )
        completion = self._start_inflight_operation()

        try:
            response = await self._get_flags_decision(
                distinct_id,
                groups=resolved_groups,
                person_properties=person_properties,
                group_properties=group_properties,
                disable_geoip=disable_geoip,
                flag_keys=flag_keys,
                device_id=device_id,
                person_property_keys_known_absent=person_keys_known_absent,
                group_property_keys_known_absent=group_keys_known_absent,
            )
            request_id = response.get("requestId")
            raw_evaluated_at = response.get("evaluatedAt")
            evaluated_at = (
                raw_evaluated_at if isinstance(raw_evaluated_at, int) else None
            )
            errors_while_computing = bool(
                response.get("errorsWhileComputingFlags", False)
            )
            minimal_flag_called_events = response.get("minimalFlagCalledEvents") is True
            for key, detail in response.get("flags", {}).items():
                if requested_keys is not None and key not in requested_keys:
                    continue
                records[key] = _RemoteFlagRecord(detail)
        except QuotaLimitError:
            self.log.warning(
                "[FEATURE FLAGS] Feature flag evaluation was quota limited"
            )
            quota_limited = True
        except Exception as error:
            self.log.error(
                "[FEATURE FLAGS] Async evaluation failed (%s, status=%s)",
                type(error).__name__,
                getattr(error, "status", None),
            )
        finally:
            self._finish_inflight_operation(completion)

        return FeatureFlagEvaluations(
            host=host,
            distinct_id=str(distinct_id),
            flags=records,
            groups=resolved_groups,
            disable_geoip=disable_geoip,
            request_id=request_id,
            evaluated_at=evaluated_at,
            errors_while_computing=errors_while_computing,
            quota_limited=quota_limited,
            minimal_flag_called_events=minimal_flag_called_events,
        )

    async def get_remote_config_payload(self, key: str) -> Optional[Any]:
        """Fetch and decrypt a remote-config payload without blocking the loop."""
        if self.disabled:
            return None
        if self.secret_key is None:
            self.log.warning(
                "[FEATURE FLAGS] secret_key is required to fetch remote config"
            )
            return None
        if not self._accepting:
            return None
        completion = self._start_inflight_operation()
        try:
            return await _async_remote_config(
                self.secret_key,
                self.api_key,
                self.host,
                key,
                timeout=self.feature_flags_request_timeout_seconds,
                client=self._get_http_client(),
            )
        except Exception as error:
            self.log.error(
                "[FEATURE FLAGS] Async remote config failed (%s, status=%s)",
                type(error).__name__,
                getattr(error, "status", None),
            )
            return None
        finally:
            self._finish_inflight_operation(completion)

    def _capture_feature_flag_called_if_needed(
        self,
        *,
        distinct_id: ID_TYPES,
        key: str,
        response: Optional[FlagValue],
        properties: dict[str, Any],
        groups: Optional[Mapping[str, Union[str, int]]] = None,
        disable_geoip: Optional[bool] = None,
        has_experiment: Optional[bool] = None,
        minimal_flag_called_events: bool = False,
        details: Optional[_FeatureFlag] = None,
        value_from_details: bool = False,
    ) -> None:
        capture_groups = {
            str(group_type): _stringify_id(group_key)
            for group_type, group_key in (groups or {}).items()
        }
        _capture_flag_events(
            self.capture,
            self.distinct_ids_feature_flags_reported,
            self._experiment_exposures_reported,
            distinct_id=distinct_id,
            key=key,
            response=response,
            properties=properties,
            groups=groups,
            capture_groups=capture_groups,
            disable_geoip=disable_geoip,
            has_experiment=has_experiment,
            minimal_flag_called_events=minimal_flag_called_events,
            details=details,
            value_from_details=value_from_details,
        )

    def _pending_queue_items(self) -> int:
        return sum(lane.pending_items() for lane in self._lanes)

    def _defer_lifecycle_call(self, awaitable) -> None:
        task = asyncio.create_task(_run_outside_processing_event(awaitable))
        self._deferred_lifecycle_tasks.add(task)
        task.add_done_callback(self._deferred_lifecycle_tasks.discard)

    def _discard_undrainable_queue(self, lane: _AsyncLane) -> None:
        discarded = 0
        while True:
            try:
                lane.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            lane.queue.task_done()
            discarded += 1

        orphaned = lane.pending_items()
        for _ in range(orphaned):
            lane.queue.task_done()
        discarded += orphaned
        if discarded:
            self.log.warning(
                "discarded %d async %s capture items because all workers exited",
                discarded,
                lane.name,
            )

    async def _wait_for_queue_drain(
        self, lane: _AsyncLane, deadline: Optional[float]
    ) -> None:
        live_workers = [task for task in lane.worker_tasks if not task.done()]
        if not live_workers:
            self._discard_undrainable_queue(lane)
            return

        queue_join = asyncio.create_task(lane.queue.join())

        async def wait_for_workers() -> None:
            await asyncio.wait(live_workers, return_when=asyncio.ALL_COMPLETED)

        workers_finished = asyncio.create_task(wait_for_workers())
        try:
            timeout = (
                None
                if deadline is None
                else max(0.0, deadline - asyncio.get_running_loop().time())
            )
            done, _ = await asyncio.wait(
                {queue_join, workers_finished},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                raise asyncio.TimeoutError
            if queue_join in done:
                await queue_join
                return

            self._discard_undrainable_queue(lane)
            await queue_join
        finally:
            for task in (queue_join, workers_finished):
                if not task.done():
                    task.cancel()
            await asyncio.gather(queue_join, workers_finished, return_exceptions=True)

    async def flush(self, timeout_seconds: Optional[float] = 10) -> None:
        """Drain queued analytics and AI events while keeping the client open.

        Await this before a short-lived handler returns rather than calling
        ``shutdown()`` per request.
        """
        if asyncio.current_task() in self._all_worker_tasks() or _is_processing_event():
            self._defer_lifecycle_call(self.flush(timeout_seconds))
            return
        if not self.send or self.disabled or self._pending_queue_items() == 0:
            return
        pending_lanes = [lane for lane in self._lanes if lane.pending_items()]
        for lane in pending_lanes:
            self._ensure_workers_started(lane)
        deadline = (
            None
            if timeout_seconds is None
            else asyncio.get_running_loop().time() + timeout_seconds
        )
        try:
            # Wake every lane before waiting on any, so one lane's partial
            # batch does not wait out its flush_interval behind the other.
            for lane in pending_lanes:
                for consumer in lane.consumers:
                    consumer.request_flush()

            for lane in pending_lanes:
                await self._wait_for_queue_drain(lane, deadline)
        except asyncio.TimeoutError:
            self.log.warning(
                "flush timed out after %s seconds with %s items pending",
                timeout_seconds,
                self._pending_queue_items(),
            )

    async def _close_transport(self) -> None:
        http_client = self._http_client
        self._http_client = None
        if http_client is not None:
            await http_client.aclose()

    async def shutdown(self) -> None:
        """Flush queued events, stop async workers, and close HTTP transports.

        Await this once at app teardown, or use ``async with AsyncPosthog(...)``.
        Don't reuse the client afterward.
        """
        current = asyncio.current_task()
        if (
            current in self._all_worker_tasks()
            or current in self._immediate_callers
            or _is_processing_event()
        ):
            self._accepting = False
            self._defer_lifecycle_call(self.shutdown())
            return

        async with self._shutdown_lock:
            if self._closed:
                return
            self._bind_loop()
            self._accepting = False
            errors: list[Exception] = []

            pending_operations = [
                completion
                for completion in self._inflight_operations
                if not completion.done()
            ]
            if pending_operations:
                await asyncio.gather(*pending_operations, return_exceptions=True)

            try:
                await self.flush(timeout_seconds=None)
            except Exception as error:
                self.log.exception("Failed to flush async capture queue")
                errors.append(error)

            try:
                for lane in self._lanes:
                    live_workers = [t for t in lane.worker_tasks if not t.done()]
                    for _ in live_workers:
                        await lane.queue.put(_STOP)
                worker_tasks = self._all_worker_tasks()
                if worker_tasks:
                    await asyncio.gather(*worker_tasks, return_exceptions=True)
            except Exception as error:
                self.log.exception("Failed to stop async capture workers")
                errors.append(error)
            finally:
                for lane in self._lanes:
                    lane.worker_tasks.clear()
                    lane.consumers.clear()

            try:
                await self._close_transport()
            except Exception as error:
                self.log.exception("Failed to close async capture transport")
                errors.append(error)

            if self._emails is not None:
                try:
                    await self._emails.aclose()
                except Exception as error:
                    self.log.exception("Failed to close the async email transport")
                    errors.append(error)

            try:
                self._unregister_duplicate_client()
            except Exception as error:
                self.log.exception("Failed to unregister async client")
                errors.append(error)

            self.distinct_ids_feature_flags_reported.clear()
            self._experiment_exposures_reported.clear()
            self._closed = True
            if errors and self.debug:
                raise errors[0]

    async def join(self) -> None:
        """Alias for ``await shutdown()``."""
        await self.shutdown()


class AsyncPosthog(AsyncClient):
    """Customer-facing name for :class:`AsyncClient`."""

    pass
