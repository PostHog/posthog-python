from typing import TYPE_CHECKING, Any, Optional, cast

from .. import contexts
from ..client import Client
from ..tracing._context import _enrich_current_span
from ..exception_utils import (
    _ExceptionCaptureMetadata,
    _capture_exception_with_metadata,
)
from ._tracing_headers import _apply_tracing_headers, _resolve_capture_tracing_headers

try:
    from asgiref.sync import iscoroutinefunction, markcoroutinefunction
except ImportError:
    # Fallback for older Django versions without asgiref
    import asyncio.coroutines
    import inspect

    # Same check as the deprecated asyncio.iscoroutinefunction, which also
    # accepts callables marked with `_is_coroutine` by older asgiref versions.
    _legacy_coroutine_marker = getattr(asyncio.coroutines, "_is_coroutine", object())

    def _iscoroutinefunction(func):
        return (
            inspect.iscoroutinefunction(func)
            or getattr(func, "_is_coroutine", None) is _legacy_coroutine_marker
        )

    iscoroutinefunction = _iscoroutinefunction

    # No-op fallback for markcoroutinefunction
    # Older Django versions without asgiref typically don't support async middleware anyway
    def markcoroutinefunction(func):
        return func


def _url_without_query(url):
    # type: (str) -> str
    """Return ``url`` without its query string and fragment.

    Django percent-encodes "?" and "#" in the path, so the first "?" starts the
    query. Avoid ``urlsplit``: it re-validates bracketed hosts and raises for
    some that Django accepts, such as ``[1:2]``.
    """
    if not url:
        return url
    return url.split("?", 1)[0].split("#", 1)[0]


if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse  # noqa: F401
    from typing import Callable, Dict, Any, Union, Awaitable  # noqa: F401


class PosthogContextMiddleware:
    """Middleware to automatically track Django requests.

    Place this after ``AuthenticationMiddleware`` in Django's ``MIDDLEWARE`` list so
    ``request.user`` identity and email are available. In Django REST Framework apps,
    pair it with ``posthog.integrations.drf.exception_handler`` to capture handled API errors.

    The middleware reads ``request.user`` before your view runs. After calling
    ``django.contrib.auth.login()`` in a login or signup view, call
    ``identify_context(str(user.pk))`` or hook ``user_logged_in`` so events in that
    request attach to the user.

    This middleware wraps all calls with a posthog context. It attempts to extract the following from the request:
    - Session ID, (extracted from `X-POSTHOG-SESSION-ID`)
    - Distinct ID, (extracted from `X-POSTHOG-DISTINCT-ID`, falling back to the authenticated request user ID)
    - Authenticated user email as `email`
    - Request URL without its query string as `$current_url`
    - Request method as `$request_method`
    - Request path as `$request_path`
    - Forwarded IP address as `$ip`
    - User agent as `$user_agent`

    Configure the integration with these Django settings:
    - `POSTHOG_MW_CLIENT`: client used for automatic exception capture, or the global client.
      This does not redirect events explicitly captured through other clients.
    - `POSTHOG_MW_CAPTURE_EXCEPTIONS`: `False` enables context enrichment only;
      `True` enables automatic exception capture; `None` inherits the effective client's
      `enable_exception_autocapture`. When omitted, the legacy default is `True`.
    - `POSTHOG_MW_REQUEST_FILTER`: a callback receiving the request. Returning `False`
      disables both enrichment and automatic exception capture for that request.
    - `POSTHOG_MW_EXTRA_PROPERTIES`: a callback returning additional event properties.
    - `POSTHOG_MW_CAPTURE_TRACING_HEADERS`: read PostHog identity and session headers
      as request-scoped analytics context (default: `True`). Explicit capture IDs and
      event properties take precedence. These values are never authentication or
      authorization. Authenticated Django user identity remains the fallback when no
      usable header ID is available or header capture is disabled.
    - `POSTHOG_MW_TRUST_TRACING_HEADERS`: deprecated alias for
      `POSTHOG_MW_CAPTURE_TRACING_HEADERS`; the capture-named setting takes precedence.
    - `POSTHOG_MW_PROPERTIES_MAP`: an optional callback transforming request properties.

    The old `POSTHOG_MW_EXTRA_TAGS` and `POSTHOG_MW_TAG_MAP` settings remain aliases;
    the property-named settings take precedence when both are configured.

    Request properties are included on all events captured within the active context,
    including when automatic exception capture is disabled.
    See the context documentation for more information. The extracted distinct ID and session ID,
    if found, are used to associate all events captured in the middleware context with the same distinct ID
    and session as currently active on the frontend. See the documentation for `set_context_session`
    and `identify_context` for more details.

    This middleware is hybrid-capable: it supports both WSGI (sync) and ASGI (async) Django applications. The middleware
    detects at initialization whether the next middleware in the chain is async or sync, and adapts its behavior accordingly.
    This ensures compatibility with both pure sync and pure async middleware chains, as well as mixed chains in ASGI mode.
    """

    sync_capable = True
    async_capable = True

    def __init__(self, get_response):
        # type: (Union[Callable[[HttpRequest], HttpResponse], Callable[[HttpRequest], Awaitable[HttpResponse]]]) -> None
        """
        Initialize the middleware with Django's next handler.

        Args:
            get_response: The next middleware or view handler in Django's
                middleware chain. May be synchronous or asynchronous.
        """
        self.get_response = get_response
        self._is_coroutine = iscoroutinefunction(get_response)

        # Mark this instance as a coroutine function if get_response is async
        # This is required for Django to correctly detect async middleware
        if self._is_coroutine:
            markcoroutinefunction(self)

        from django.conf import settings

        self._configure_callbacks(settings)

        capture_exceptions = getattr(settings, "POSTHOG_MW_CAPTURE_EXCEPTIONS", True)
        self.capture_exceptions: Optional[bool] = (
            capture_exceptions
            if capture_exceptions is None or isinstance(capture_exceptions, bool)
            else True
        )
        capture_tracing_headers = getattr(
            settings, "POSTHOG_MW_CAPTURE_TRACING_HEADERS", None
        )
        trust_tracing_headers = getattr(
            settings, "POSTHOG_MW_TRUST_TRACING_HEADERS", None
        )
        self.capture_tracing_headers = _resolve_capture_tracing_headers(
            capture_tracing_headers,
            trust_tracing_headers,
            canonical_name="POSTHOG_MW_CAPTURE_TRACING_HEADERS",
            deprecated_name="POSTHOG_MW_TRUST_TRACING_HEADERS",
        )

        if hasattr(settings, "POSTHOG_MW_CLIENT") and isinstance(
            settings.POSTHOG_MW_CLIENT, Client
        ):
            self.client = cast("Optional[Client]", settings.POSTHOG_MW_CLIENT)
        else:
            self.client = None

    def _configure_callbacks(self, settings) -> None:
        extra_properties = (
            settings.POSTHOG_MW_EXTRA_PROPERTIES
            if hasattr(settings, "POSTHOG_MW_EXTRA_PROPERTIES")
            else getattr(settings, "POSTHOG_MW_EXTRA_TAGS", None)
        )
        self.extra_properties = (
            cast("Callable[[HttpRequest], Dict[str, Any]]", extra_properties)
            if callable(extra_properties)
            else None
        )

        if hasattr(settings, "POSTHOG_MW_REQUEST_FILTER") and callable(
            settings.POSTHOG_MW_REQUEST_FILTER
        ):
            self.request_filter = cast(
                "Optional[Callable[[HttpRequest], bool]]",
                settings.POSTHOG_MW_REQUEST_FILTER,
            )
        else:
            self.request_filter = None

        properties_map = (
            settings.POSTHOG_MW_PROPERTIES_MAP
            if hasattr(settings, "POSTHOG_MW_PROPERTIES_MAP")
            else getattr(settings, "POSTHOG_MW_TAG_MAP", None)
        )
        self.properties_map = (
            cast("Callable[[Dict[str, Any]], Dict[str, Any]]", properties_map)
            if callable(properties_map)
            else None
        )

    @property
    def trust_tracing_headers(self) -> bool:
        """Deprecated alias for ``capture_tracing_headers``."""
        return self.capture_tracing_headers

    @trust_tracing_headers.setter
    def trust_tracing_headers(self, enabled: bool) -> None:
        self.capture_tracing_headers = enabled

    @property
    def extra_tags(self):
        """Compatibility alias for ``extra_properties``."""
        return self.extra_properties

    @extra_tags.setter
    def extra_tags(self, callback):
        self.extra_properties = callback

    @property
    def tag_map(self):
        """Compatibility alias for ``properties_map``."""
        return self.properties_map

    @tag_map.setter
    def tag_map(self, callback):
        self.properties_map = callback

    def extract_tags(self, request):
        # type: (HttpRequest) -> Dict[str, Any]
        """Compatibility alias for ``extract_properties``."""
        return self.extract_properties(request)

    def extract_properties(self, request):
        # type: (HttpRequest) -> Dict[str, Any]
        """Extract event properties and identity from a synchronous request."""
        user_id, user_email = self.extract_request_user(request)
        return self._build_tags(request, user_id, user_email)

    def _build_tags(self, request, user_id, user_email):
        # type: (HttpRequest, Optional[str], Optional[str]) -> Dict[str, Any]
        """
        Build tags dict from request and user info.

        Centralized tag extraction logic used by both sync and async paths.
        """
        tags = {}

        _apply_tracing_headers(
            request.headers.get,
            self.capture_tracing_headers,
            fallback_distinct_id=user_id,
        )

        # Extract user email
        if user_email:
            tags["email"] = user_email

        # Extract current URL without the query string, as the Flask and ASGI
        # integrations do. The path remains available as `$request_path`.
        # Django can raise ValueError for hosts it accepted (e.g. `[1:2]` with a
        # dot-segment path); leave the URL out rather than fail the request.
        try:
            absolute_url = _url_without_query(request.build_absolute_uri())
        except ValueError:
            absolute_url = None
        if absolute_url:
            tags["$current_url"] = absolute_url

        # Extract request method
        if request.method:
            tags["$request_method"] = request.method

        # Extract request path
        if request.path:
            tags["$request_path"] = request.path

        # Extract the first forwarded IP address; proxies append theirs after it
        forwarded_for = request.headers.get("X-Forwarded-For") or ""
        ip_address = forwarded_for.split(",", 1)[0].strip()
        if ip_address:
            tags["$ip"] = ip_address

        # Extract user agent, mirrored into $raw_user_agent — the standardized
        # property PostHog's server-side classification (e.g. bot detection) reads
        user_agent = request.headers.get("User-Agent")
        if user_agent:
            tags["$user_agent"] = user_agent
            tags["$raw_user_agent"] = user_agent

        return self._transform_properties(request, tags)

    def _transform_properties(self, request, tags):
        # Apply application-specific properties, then the optional transform.
        if self.extra_properties:
            extra = self.extra_properties(request)
            if extra:
                tags.update(extra)

        if self.properties_map:
            tags = self.properties_map(tags)

        return tags

    def extract_request_user(self, request):
        # type: (HttpRequest) -> tuple[Optional[str], Optional[str]]
        """Extract user ID and email from request in sync context."""
        user = getattr(request, "user", None)
        return self._resolve_user_details(user)

    async def aextract_tags(self, request):
        # type: (HttpRequest) -> Dict[str, Any]
        """Compatibility alias for ``aextract_properties``."""
        return await self.aextract_properties(request)

    async def aextract_properties(self, request):
        # type: (HttpRequest) -> Dict[str, Any]
        """
        Async version of extract_properties for use in async request handling.

        Uses await request.auser() instead of request.user to avoid
        SynchronousOnlyOperation in async context.

        Follows Django's naming convention for async methods (auser, asave, etc.).
        """
        user_id, user_email = await self.aextract_request_user(request)
        return self._build_tags(request, user_id, user_email)

    async def aextract_request_user(self, request):
        # type: (HttpRequest) -> tuple[Optional[str], Optional[str]]
        """
        Async version of extract_request_user for use in async request handling.

        Uses await request.auser() instead of request.user to avoid
        SynchronousOnlyOperation in async context.

        Follows Django's naming convention for async methods (auser, asave, etc.).
        """
        auser = getattr(request, "auser", None)
        if callable(auser):
            try:
                user = await auser()
                return self._resolve_user_details(user)
            except Exception:
                # If auser() fails, return empty - don't break the request
                # Real errors (permissions, broken auth) will be logged by Django
                return None, None

        # Fallback for test requests without auser
        return None, None

    def _resolve_user_details(self, user):
        # type: (Any) -> tuple[Optional[str], Optional[str]]
        """
        Extract user ID and email from a user object.

        Handles both authenticated and unauthenticated users, as well as
        legacy Django where is_authenticated was a method.
        """
        user_id = None
        email = None

        if user is None:
            return user_id, email

        # Handle is_authenticated (property in modern Django, method in legacy)
        is_authenticated = getattr(user, "is_authenticated", False)
        if callable(is_authenticated):
            is_authenticated = is_authenticated()

        if not is_authenticated:
            return user_id, email

        # Extract user primary key
        user_pk = getattr(user, "pk", None)
        if user_pk is not None:
            user_id = str(user_pk)

        # Extract user email
        user_email = getattr(user, "email", None)
        if user_email:
            email = str(user_email)

        return user_id, email

    def __call__(self, request):
        # type: (HttpRequest) -> Union[HttpResponse, Awaitable[HttpResponse]]
        """
        Unified entry point for both sync and async request handling.

        When sync_capable and async_capable are both True, Django passes requests
        without conversion. This method detects the mode and routes accordingly.
        """
        if self._is_coroutine:
            return self.__acall__(request)
        else:
            # Synchronous path
            if self.request_filter and not self.request_filter(request):
                return self.get_response(request)

            with contexts.new_context(
                capture_exceptions=self.capture_exceptions, client=self.client
            ):
                for k, v in self.extract_tags(request).items():
                    contexts.tag(k, v)

                _enrich_current_span()
                return self.get_response(request)

    async def __acall__(self, request):
        # type: (HttpRequest) -> Awaitable[HttpResponse]
        """
        Asynchronous entry point for async request handling.

        This method is called when the middleware chain is async.
        Uses aextract_tags() which calls request.auser() to avoid
        SynchronousOnlyOperation when accessing user in async context.
        """
        if self.request_filter and not self.request_filter(request):
            return await self.get_response(request)

        with contexts.new_context(
            capture_exceptions=self.capture_exceptions, client=self.client
        ):
            for k, v in (await self.aextract_tags(request)).items():
                contexts.tag(k, v)

            _enrich_current_span()
            return await self.get_response(request)

    def process_exception(self, request, exception):
        # type: (HttpRequest, Exception) -> None
        """
        Process exceptions from views and downstream middleware.

        Django calls this WHILE still inside the context created by __call__,
        so request tags have already been extracted and set. This method just
        needs to capture the exception directly.

        Django converts view exceptions into responses before they propagate through
        the middleware stack, so the context manager in __call__/__acall__ never sees them.

        Note: Django's process_exception is always synchronous, even for async views.
        """
        if self.request_filter and not self.request_filter(request):
            return

        capture_exceptions = (
            self.capture_exceptions
            if self.capture_exceptions is not None
            else contexts._default_capture_exceptions(self.client)
        )
        if not capture_exceptions:
            return

        # Context and tags already set by __call__ or __acall__
        # Just capture the exception
        capture_metadata: _ExceptionCaptureMetadata = {
            "level": "error",
            "source": "django.middleware",
            "mechanism": {"type": "middleware", "handled": False},
        }
        if self.client:
            _capture_exception_with_metadata(self.client, exception, capture_metadata)
        else:
            from .. import capture_exception

            cast(Any, capture_exception)(exception, _capture_metadata=capture_metadata)
