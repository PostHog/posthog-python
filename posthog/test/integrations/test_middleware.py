from posthog.contexts import (
    new_context,
    get_context_session_id,
    get_context_distinct_id,
    get_tags,
)
import unittest
from contextlib import contextmanager
from unittest.mock import Mock, patch
import asyncio
from parameterized import parameterized

# Configure Django settings before importing middleware
import django
from django.conf import settings
from django.test import override_settings

if not settings.configured:
    settings.configure(
        DEBUG=True,
        SECRET_KEY="test-secret-key",
        INSTALLED_APPS=[],
        MIDDLEWARE=[],
    )
    django.setup()

from posthog.integrations.django import PosthogContextMiddleware
from posthog.test.test_feature_flag_called_minimization import (
    _CapturedEventsMixin,
    _flags_response,
)


class MockRequest:
    """Mock Django HttpRequest object"""

    def __init__(
        self,
        headers=None,
        method="GET",
        path="/test",
        host="example.com",
        is_secure=False,
        query_string="",
    ):
        self.headers = headers or {}
        self.method = method
        self.path = path
        self._host = host
        self._is_secure = is_secure
        self._query_string = query_string

    def build_absolute_uri(self):
        scheme = "https" if self._is_secure else "http"
        query = f"?{self._query_string}" if self._query_string else ""
        return f"{scheme}://{self._host}{self.path}{query}"


class TestPosthogContextMiddleware(unittest.TestCase):
    def create_middleware(
        self,
        extra_tags=None,
        request_filter=None,
        tag_map=None,
        capture_exceptions=True,
        get_response=None,
        capture_tracing_headers=True,
    ):
        """Helper to create middleware instance with mock Django settings"""
        if get_response is None:
            get_response = Mock()

        with patch("django.conf.settings") as mock_settings:
            # Configure mock settings
            mock_settings.POSTHOG_MW_EXTRA_TAGS = extra_tags
            mock_settings.POSTHOG_MW_REQUEST_FILTER = request_filter
            mock_settings.POSTHOG_MW_TAG_MAP = tag_map
            mock_settings.POSTHOG_MW_CAPTURE_EXCEPTIONS = capture_exceptions
            mock_settings.POSTHOG_MW_CLIENT = None
            mock_settings.POSTHOG_MW_CAPTURE_TRACING_HEADERS = capture_tracing_headers
            mock_settings.POSTHOG_MW_TRUST_TRACING_HEADERS = None

            # Make hasattr work correctly
            def mock_hasattr(obj, name):
                return name in [
                    "POSTHOG_MW_EXTRA_TAGS",
                    "POSTHOG_MW_REQUEST_FILTER",
                    "POSTHOG_MW_TAG_MAP",
                    "POSTHOG_MW_CAPTURE_EXCEPTIONS",
                    "POSTHOG_MW_CLIENT",
                ]

            with patch("builtins.hasattr", side_effect=mock_hasattr):
                middleware = PosthogContextMiddleware(get_response)

        return middleware

    def test_extract_tags_basic(self):
        with new_context():
            """Test basic tag extraction from request"""
            middleware = self.create_middleware()
            request = MockRequest(
                headers={
                    "X-POSTHOG-SESSION-ID": "session-123",
                    "X-POSTHOG-DISTINCT-ID": "user-456",
                    "User-Agent": "TestAgent/1.0",
                },
                method="POST",
                path="/api/test",
                host="example.com",
                is_secure=True,
            )

            tags = middleware.extract_tags(request)

            self.assertEqual(get_context_session_id(), "session-123")
            self.assertEqual(get_context_distinct_id(), "user-456")
            self.assertEqual(tags["$current_url"], "https://example.com/api/test")
            self.assertEqual(tags["$request_method"], "POST")
            self.assertEqual(tags["$user_agent"], "TestAgent/1.0")
            self.assertEqual(tags["$raw_user_agent"], "TestAgent/1.0")

    def test_extract_tags_missing_headers(self):
        """Test tag extraction when PostHog headers are missing"""

        with new_context():
            middleware = self.create_middleware()
            request = MockRequest(headers={}, method="GET", path="/home")

            tags = middleware.extract_tags(request)

            self.assertIsNone(get_context_session_id())
            self.assertIsNone(get_context_distinct_id())
            self.assertEqual(tags["$current_url"], "http://example.com/home")
            self.assertEqual(tags["$request_method"], "GET")

    def test_extract_tags_omits_query_string_from_current_url(self):
        """`$current_url` leaves out the query string"""

        with new_context():
            middleware = self.create_middleware()
            request = MockRequest(
                path="/items/42/",
                is_secure=True,
                query_string="a=1&b=2",
            )

            tags = middleware.extract_tags(request)

            self.assertEqual(tags["$current_url"], "https://example.com/items/42/")
            self.assertEqual(tags["$request_path"], "/items/42/")

    @override_settings(ALLOWED_HOSTS=["example.com"])
    def test_extract_tags_omits_query_string_from_real_django_request(self):
        """A real Django request keeps scheme, host and path, but not the query"""
        from django.test import RequestFactory

        with new_context():
            middleware = self.create_middleware()
            request = RequestFactory().get(
                "/items/42/",
                {"a": "query-value"},
                HTTP_HOST="example.com",
                secure=True,
            )

            tags = middleware.extract_tags(request)

            self.assertEqual(tags["$current_url"], "https://example.com/items/42/")
            self.assertNotIn("query-value", str(tags))

    @parameterized.expand(
        [
            ("no_query", "https://example.com/a/b", "https://example.com/a/b"),
            ("query", "https://example.com/a?x=1", "https://example.com/a"),
            ("fragment", "https://example.com/a?x=1#y", "https://example.com/a"),
            ("port", "http://example.com:8000/a?x=1", "http://example.com:8000/a"),
            ("empty", "", ""),
        ]
    )
    def test_url_without_query(self, _name, url, expected):
        from posthog.integrations.django import _url_without_query

        self.assertEqual(_url_without_query(url), expected)

    def _settings_middleware(self, get_response, client=None, capture_exceptions=False):
        with override_settings(
            POSTHOG_MW_CAPTURE_EXCEPTIONS=capture_exceptions,
            POSTHOG_MW_CAPTURE_TRACING_HEADERS=False,
        ):
            middleware = PosthogContextMiddleware(get_response)
        middleware.client = client
        return middleware

    @parameterized.expand([("path", "/items/42/"), ("dot_segment_path", "/a/../b/")])
    @override_settings(ALLOWED_HOSTS=["*"])
    def test_sync_request_with_malformed_bracketed_host_is_served(self, _name, path):
        """Django accepts `[1:2]`; the middleware must not fail the request"""
        from django.test import RequestFactory

        response = object()
        request = RequestFactory().get(path, {"a": "1"}, HTTP_HOST="[1:2]")
        middleware = self._settings_middleware(Mock(return_value=response))

        self.assertIs(middleware(request), response)

    @override_settings(ALLOWED_HOSTS=["*"])
    def test_async_request_with_malformed_bracketed_host_is_served(self):
        from django.test import RequestFactory

        response = object()
        request = RequestFactory().get("/items/42/", HTTP_HOST="[1:2]")

        async def get_response(_request):
            return response

        middleware = self._settings_middleware(get_response)

        self.assertIs(asyncio.run(middleware(request)), response)

    @override_settings(ALLOWED_HOSTS=["*"])
    def test_malformed_bracketed_host_is_not_captured_as_exception(self):
        from django.test import RequestFactory

        request = RequestFactory().get("/items/42/", HTTP_HOST="[1:2]")
        client = Mock()
        middleware = self._settings_middleware(
            Mock(return_value=object()), client=client, capture_exceptions=True
        )

        middleware(request)

        client.capture_exception.assert_not_called()

    @parameterized.expand(
        [
            ("path", "/items/42/", "http://[1:2]/items/42/"),
            (
                "dot_segment_path",
                "/a/../b/",
                "http://[1:2]/a/../b/" if django.VERSION >= (5, 2, 20) else None,
            ),
        ]
    )
    @override_settings(ALLOWED_HOSTS=["*"])
    def test_malformed_bracketed_host_current_url(self, _name, path, expected):
        from django.test import RequestFactory

        request = RequestFactory().get(path, {"a": "1"}, HTTP_HOST="[1:2]")
        with new_context():
            tags = self._settings_middleware(Mock()).extract_tags(request)

        self.assertEqual(tags.get("$current_url"), expected)
        self.assertEqual(tags["$request_path"], path)

    @override_settings(ALLOWED_HOSTS=["*"])
    def test_valid_ipv6_host_is_kept(self):
        from django.test import RequestFactory

        request = RequestFactory().get("/items/42/", {"a": "1"}, HTTP_HOST="[::1]:8000")
        with new_context():
            tags = self._settings_middleware(Mock()).extract_tags(request)

        self.assertEqual(tags["$current_url"], "http://[::1]:8000/items/42/")

    @override_settings(ALLOWED_HOSTS=["example.com"])
    def test_encoded_question_mark_in_path_is_kept(self):
        from django.test import RequestFactory

        request = RequestFactory().get("/a%3Fb/", {"x": "1"}, HTTP_HOST="example.com")
        with new_context():
            tags = self._settings_middleware(Mock()).extract_tags(request)

        self.assertEqual(tags["$current_url"], "http://example.com/a%3Fb/")

    @parameterized.expand(
        [
            ("missing", None, None),
            ("single", "203.0.113.5", "203.0.113.5"),
            ("proxy_chain", "203.0.113.5, 10.0.0.1, 10.0.0.2", "203.0.113.5"),
            ("no_spaces", "2001:db8::1,10.0.0.1", "2001:db8::1"),
            ("padded", " 203.0.113.5 , 10.0.0.1", "203.0.113.5"),
            ("empty_first_entry", ", 10.0.0.1", None),
            ("blank", " ", None),
        ]
    )
    def test_extract_tags_ip_is_first_forwarded_address(self, _name, header, expected):
        with new_context():
            headers = {} if header is None else {"X-Forwarded-For": header}
            tags = self.create_middleware().extract_tags(MockRequest(headers=headers))

        if expected is None:
            self.assertNotIn("$ip", tags)
        else:
            self.assertEqual(tags["$ip"], expected)

    def test_extract_tags_partial_headers(self):
        """Test tag extraction with only some PostHog headers present"""

        with new_context():
            middleware = self.create_middleware()
            request = MockRequest(
                headers={"X-POSTHOG-SESSION-ID": "session-only"}, method="PUT"
            )

            tags = middleware.extract_tags(request)

            self.assertEqual(get_context_session_id(), "session-only")
            self.assertIsNone(get_context_distinct_id())
            self.assertEqual(tags["$request_method"], "PUT")

    @parameterized.expand(
        [
            (
                "session_control_chars",
                "X-POSTHOG-SESSION-ID",
                "  session\n-\t123\x85  ",
                get_context_session_id,
                "session-123",
                None,
            ),
            (
                "distinct_empty_falls_back_to_user",
                "X-POSTHOG-DISTINCT-ID",
                "\r\n  ",
                get_context_distinct_id,
                "42",
                42,
            ),
        ]
    )
    def test_extract_tags_sanitizes_tracing_header(
        self, _name, header_name, raw_value, get_context_value, expected_value, user_pk
    ):
        """Test tracing header values are sanitized before entering context."""

        with new_context():
            middleware = self.create_middleware()
            request = MockRequest(headers={header_name: raw_value}, method="GET")
            if user_pk is not None:
                user = Mock()
                user.is_authenticated = True
                user.pk = user_pk
                request.user = user

            middleware.extract_tags(request)

            self.assertEqual(get_context_value(), expected_value)

    @parameterized.expand(
        [
            (
                "session_non_string",
                "X-POSTHOG-SESSION-ID",
                123,
                get_context_session_id,
            ),
            (
                "distinct_non_string",
                "X-POSTHOG-DISTINCT-ID",
                object(),
                get_context_distinct_id,
            ),
        ]
    )
    def test_extract_tags_ignores_non_string_tracing_header(
        self, _name, header_name, raw_value, get_context_value
    ):
        """Test non-string tracing header values are ignored without throwing."""

        with new_context():
            middleware = self.create_middleware()
            request = MockRequest(headers={header_name: raw_value}, method="GET")

            middleware.extract_tags(request)

            self.assertIsNone(get_context_value())

    def test_extract_tags_with_extra_tags(self):
        """Test tag extraction with extra_tags function"""

        def extra_tags_func(request):
            return {"custom_tag": "custom_value", "user_id": "789"}

        with new_context():
            middleware = self.create_middleware(extra_tags=extra_tags_func)
            request = MockRequest(
                headers={"X-POSTHOG-SESSION-ID": "session-123"}, method="GET"
            )

            tags = middleware.extract_tags(request)

            self.assertEqual(get_context_session_id(), "session-123")
            self.assertEqual(tags["custom_tag"], "custom_value")
            self.assertEqual(tags["user_id"], "789")

    def test_extract_tags_with_tag_map(self):
        """Test tag extraction with tag_map function"""

        def extra_tags_func(request):
            return {"custom_tag": "custom_value", "user_id": "789"}

        def tag_map_func(tags):
            if "custom_tag" in tags:
                tags["mapped_custom_tag"] = f"mapped_{tags['custom_tag']}"
                del tags["custom_tag"]
            return tags

        with new_context():
            middleware = self.create_middleware(
                tag_map=tag_map_func, extra_tags=extra_tags_func
            )
            request = MockRequest(
                headers={"X-POSTHOG-SESSION-ID": "session-123"}, method="GET"
            )

            tags = middleware.extract_tags(request)

            self.assertEqual(tags["mapped_custom_tag"], "mapped_custom_value")

    def test_extract_tags_extra_tags_returns_none(self):
        """Test tag extraction when extra_tags returns None"""

        def extra_tags_func(request):
            return None

        middleware = self.create_middleware(extra_tags=extra_tags_func)
        request = MockRequest(method="GET")

        tags = middleware.extract_tags(request)

        self.assertEqual(tags["$request_method"], "GET")
        # Should not crash when extra_tags returns None

    def test_extract_tags_extra_tags_returns_empty_dict(self):
        """Test tag extraction when extra_tags returns empty dict"""

        def extra_tags_func(request):
            return {}

        middleware = self.create_middleware(extra_tags=extra_tags_func)
        request = MockRequest(method="PATCH")

        tags = middleware.extract_tags(request)

        self.assertEqual(tags["$request_method"], "PATCH")

    def test_process_exception_called_during_view_exception(self):
        """
        Unit test verifying process_exception captures exceptions per Django's contract.

        Since this is a library test (no Django runtime), we simulate how Django
        would invoke our middleware in production:
        1. Middleware.__call__ creates context with request tags
        2. View raises exception inside get_response
        3. Django's BaseHandler catches it, calls process_exception, returns error response
        4. Exception never propagates to middleware's context manager

        We manually call process_exception to simulate Django's behavior - this is
        the only way to test the hook without a full Django integration test.
        """
        mock_client = Mock()
        view_exception = ValueError("View raised this error")
        error_response = Mock(status_code=500)

        def mock_get_response(request):
            # Simulate Django's exception handling: catches view exception,
            # calls process_exception hook if it exists, returns error response
            if hasattr(middleware, "process_exception"):
                middleware.process_exception(request, view_exception)
            return error_response

        middleware = self.create_middleware(get_response=mock_get_response)
        middleware.client = mock_client

        request = MockRequest(
            headers={"X-POSTHOG-DISTINCT-ID": "test-user"},
            method="POST",
            path="/api/endpoint",
        )
        response = middleware(request)

        self.assertEqual(response.status_code, 500)
        mock_client.capture_exception.assert_called_once_with(
            view_exception,
            _capture_metadata={
                "level": "error",
                "source": "django.middleware",
                "mechanism": {"type": "middleware", "handled": False},
            },
        )

    def test_process_exception_respects_capture_exceptions_false(self):
        """Verify process_exception respects capture_exceptions=False setting"""
        mock_client = Mock()
        view_exception = ValueError("Should not be captured")

        def mock_get_response(request):
            if hasattr(middleware, "process_exception"):
                middleware.process_exception(request, view_exception)
            return Mock(status_code=500)

        middleware = self.create_middleware(
            capture_exceptions=False, get_response=mock_get_response
        )
        middleware.client = mock_client

        request = MockRequest()
        middleware(request)

        mock_client.capture_exception.assert_not_called()

    def test_process_exception_respects_request_filter(self):
        """Verify process_exception respects request_filter setting"""
        mock_client = Mock()
        view_exception = ValueError("Should be filtered")

        def mock_get_response(request):
            if hasattr(middleware, "process_exception"):
                middleware.process_exception(request, view_exception)
            return Mock(status_code=500)

        middleware = self.create_middleware(
            request_filter=lambda req: False,
            capture_exceptions=True,
            get_response=mock_get_response,
        )
        middleware.client = mock_client

        request = MockRequest()
        middleware(request)

        mock_client.capture_exception.assert_not_called()


class TestPosthogContextMiddlewareSync(unittest.TestCase):
    """Test synchronous middleware behavior"""

    def test_sync_middleware_call(self):
        """Test that sync middleware correctly processes requests"""
        mock_response = Mock()
        get_response = Mock(return_value=mock_response)

        # Create middleware with sync get_response
        middleware = PosthogContextMiddleware(get_response)

        # Verify sync mode detected
        self.assertFalse(middleware._is_coroutine)

        request = MockRequest(
            headers={"X-POSTHOG-SESSION-ID": "test-session"},
            method="GET",
            path="/test",
        )

        with new_context():
            response = middleware(request)

            # Verify response returned
            self.assertEqual(response, mock_response)
            get_response.assert_called_once_with(request)

    def test_sync_middleware_with_filter(self):
        """Test sync middleware respects request filter"""
        mock_response = Mock()
        get_response = Mock(return_value=mock_response)

        # Create middleware with request filter that filters all requests
        def request_filter(req):
            return False

        middleware = PosthogContextMiddleware.__new__(PosthogContextMiddleware)
        middleware.get_response = get_response
        middleware._is_coroutine = False
        middleware.request_filter = request_filter
        middleware.capture_exceptions = True
        middleware.client = None

        request = MockRequest()

        # Should skip context creation and return response directly
        response = middleware(request)
        self.assertEqual(response, mock_response)
        get_response.assert_called_once_with(request)

    def test_view_exceptions_only_captured_via_process_exception(self):
        """
        Demonstrates that process_exception is required to capture view exceptions.

        In production Django, view exceptions don't propagate to middleware's context
        manager because Django's BaseHandler catches them first and converts them to
        error responses. Django provides the exception via process_exception hook instead.

        This unit test proves:
        1. Context manager in __call__ never sees view exceptions (Django intercepts)
        2. Only process_exception can capture them
        3. Without process_exception, exceptions are silently lost (v6.7.5 regression)

        We manually call process_exception to verify the hook works - in production,
        Django's BaseHandler would call it when a view raises.
        """
        mock_client = Mock()
        get_response = Mock(return_value=Mock(status_code=500))

        middleware = PosthogContextMiddleware(get_response)
        middleware.client = mock_client

        def get_response_simulating_django(request):
            # Simulates Django behavior: view exception converted to error response,
            # never propagates to middleware's context manager
            return Mock(status_code=500)

        middleware._sync_get_response = get_response_simulating_django

        request = MockRequest()

        response = middleware(request)
        self.assertEqual(response.status_code, 500)

        # Context manager didn't capture anything - exception was intercepted by Django
        mock_client.capture_exception.assert_not_called()

        # Verify process_exception hook exists and captures exceptions when called
        if hasattr(middleware, "process_exception"):
            exception = ValueError("View error")
            middleware.process_exception(request, exception)
            mock_client.capture_exception.assert_called_once_with(
                exception,
                _capture_metadata={
                    "level": "error",
                    "source": "django.middleware",
                    "mechanism": {"type": "middleware", "handled": False},
                },
            )
        else:
            self.fail(
                "process_exception missing - view exceptions will not be captured!"
            )


class TestPosthogContextMiddlewareAsync(unittest.TestCase):
    """Test asynchronous middleware behavior"""

    def setUp(self):
        # Header propagation tests explicitly opt in to analytics attribution.
        configuration = override_settings(POSTHOG_MW_CAPTURE_TRACING_HEADERS=True)
        configuration.enable()
        self.addCleanup(configuration.disable)

    def test_async_middleware_detection(self):
        """Test that async get_response is correctly detected"""

        async def async_get_response(request):
            return Mock()

        middleware = PosthogContextMiddleware(async_get_response)

        # Verify async mode detected
        self.assertTrue(middleware._is_coroutine)

    def test_async_middleware_call(self):
        """Test that async middleware correctly processes requests"""

        async def run_test():
            mock_response = Mock()

            async def async_get_response(request):
                return mock_response

            middleware = PosthogContextMiddleware(async_get_response)

            request = MockRequest(
                headers={"X-POSTHOG-SESSION-ID": "async-session"},
                method="POST",
                path="/async-test",
            )

            with new_context():
                # Call should return the coroutine from __acall__
                result = middleware(request)

                # Verify it's a coroutine
                self.assertTrue(asyncio.iscoroutine(result))

                # Await the result
                response = await result
                self.assertEqual(response, mock_response)

        asyncio.run(run_test())

    def test_async_middleware_with_filter(self):
        """Test async middleware respects request filter"""

        async def run_test():
            mock_response = Mock()

            async def async_get_response(request):
                return mock_response

            # Properly initialize middleware
            middleware = PosthogContextMiddleware(async_get_response)
            # Override request filter after initialization
            middleware.request_filter = lambda req: False

            request = MockRequest(headers={"X-POSTHOG-SESSION-ID": "filtered"})

            with patch.object(middleware, "aextract_tags") as extract:
                result = middleware(request)
                response = await result
                self.assertEqual(response, mock_response)
                extract.assert_not_awaited()

        asyncio.run(run_test())

    def test_async_middleware_context_propagation(self):
        """Test that async middleware properly propagates context"""

        async def run_test():
            mock_response = Mock()

            async def async_get_response(request):
                # Verify context is available during async processing
                session_id = get_context_session_id()
                self.assertEqual(session_id, "async-session-123")
                return mock_response

            middleware = PosthogContextMiddleware(async_get_response)

            request = MockRequest(
                headers={"X-POSTHOG-SESSION-ID": "async-session-123"},
                method="GET",
            )

            with new_context():
                result = middleware(request)
                await result

        asyncio.run(run_test())

    def test_async_middleware_exception_capture(self):
        """Test that async middleware captures exceptions during request processing"""

        async def run_test():
            mock_client = Mock()

            # Make async_get_response raise an exception
            async def raise_exception(request):
                raise ValueError("Async test exception")

            # Properly initialize middleware
            middleware = PosthogContextMiddleware(raise_exception)
            middleware.client = mock_client  # Override with mock client

            request = MockRequest()

            # Should capture exception and re-raise
            with self.assertRaises(ValueError):
                result = middleware(request)
                await result

            # Verify exception was captured by middleware
            mock_client.capture_exception.assert_called_once()
            captured_exception = mock_client.capture_exception.call_args[0][0]
            self.assertIsInstance(captured_exception, ValueError)
            self.assertEqual(str(captured_exception), "Async test exception")

        asyncio.run(run_test())

    def test_async_middleware_with_authenticated_user(self):
        """
        Test that async middleware correctly extracts user info in async context.

        Django's request.user is a SimpleLazyObject that defers DB access.
        In async context, accessing it directly raises SynchronousOnlyOperation.
        The middleware should use request.auser() instead.

        This tests the fix for issue #355.
        """

        async def run_test():
            mock_response = Mock()
            mock_user = Mock()
            mock_user.is_authenticated = True
            mock_user.pk = 123
            mock_user.email = "test@example.com"

            async def async_get_response(request):
                # Verify user info was extracted and set as distinct_id
                distinct_id = get_context_distinct_id()
                self.assertEqual(distinct_id, "123")
                return mock_response

            middleware = PosthogContextMiddleware(async_get_response)
            middleware.client = Mock()

            request = MockRequest(
                headers={"X-POSTHOG-SESSION-ID": "test-session"}, method="GET"
            )

            # Mock auser() to return authenticated user
            async def mock_auser():
                return mock_user

            request.auser = mock_auser

            with new_context():
                result = middleware(request)
                response = await result
                self.assertEqual(response, mock_response)

        asyncio.run(run_test())

    def test_async_middleware_with_unauthenticated_user(self):
        """
        Test that async middleware handles unauthenticated users correctly.
        """

        async def run_test():
            mock_response = Mock()
            mock_user = Mock()
            mock_user.is_authenticated = False  # Not authenticated

            async def async_get_response(request):
                # Verify no distinct_id was set (no user)
                distinct_id = get_context_distinct_id()
                self.assertIsNone(distinct_id)
                return mock_response

            middleware = PosthogContextMiddleware(async_get_response)
            middleware.client = Mock()

            request = MockRequest(
                headers={"X-POSTHOG-SESSION-ID": "test-session"}, method="GET"
            )

            async def mock_auser():
                return mock_user

            request.auser = mock_auser

            with new_context():
                result = middleware(request)
                response = await result
                self.assertEqual(response, mock_response)

        asyncio.run(run_test())

    def test_async_middleware_without_user_attribute(self):
        """
        Test that async middleware handles requests without user attribute (no auth middleware).
        """

        async def run_test():
            mock_response = Mock()

            async def async_get_response(request):
                return mock_response

            middleware = PosthogContextMiddleware(async_get_response)
            middleware.client = Mock()

            # Request without auser method (no auth middleware)
            request = MockRequest(
                headers={"X-POSTHOG-SESSION-ID": "test-session"}, method="GET"
            )

            with new_context():
                result = middleware(request)
                response = await result
                self.assertEqual(response, mock_response)

        asyncio.run(run_test())

    def test_async_middleware_with_extra_tags(self):
        """
        Test that async middleware works with extra_tags callback.
        """

        async def run_test():
            mock_response = Mock()

            def extra_tags_callback(request):
                # Simple sync callback - should work
                return {"custom_tag": "custom_value"}

            async def async_get_response(request):
                self.assertEqual(get_tags()["custom_tag"], "custom_value")
                return mock_response

            middleware = PosthogContextMiddleware(async_get_response)
            middleware.extra_tags = extra_tags_callback
            middleware.client = Mock()

            request = MockRequest(
                headers={"X-POSTHOG-SESSION-ID": "test-session"}, method="GET"
            )

            # Mock auser for no user
            async def mock_auser():
                return None

            request.auser = mock_auser

            with new_context():
                result = middleware(request)
                response = await result
                self.assertEqual(response, mock_response)

        asyncio.run(run_test())

    def test_async_middleware_with_tag_map(self):
        """
        Test that async middleware works with tag_map callback.
        """

        async def run_test():
            mock_response = Mock()

            def tag_map_callback(tags):
                # Simple sync callback - should work
                tags["mapped"] = "yes"
                return tags

            async def async_get_response(request):
                self.assertEqual(get_tags()["mapped"], "yes")
                return mock_response

            middleware = PosthogContextMiddleware(async_get_response)
            middleware.tag_map = tag_map_callback
            middleware.client = Mock()

            request = MockRequest(
                headers={"X-POSTHOG-SESSION-ID": "test-session"}, method="GET"
            )

            # Mock auser for no user
            async def mock_auser():
                return None

            request.auser = mock_auser

            with new_context():
                result = middleware(request)
                response = await result
                self.assertEqual(response, mock_response)

        asyncio.run(run_test())

    def test_async_middleware_user_extraction_with_all_headers(self):
        """
        Test async middleware extracts all request info correctly.
        """

        async def run_test():
            mock_response = Mock()
            mock_user = Mock()
            mock_user.is_authenticated = True
            mock_user.pk = 456
            mock_user.email = "async@test.com"

            async def async_get_response(request):
                # Verify all context was set correctly
                distinct_id = get_context_distinct_id()
                session_id = get_context_session_id()
                self.assertEqual(distinct_id, "456")
                self.assertEqual(session_id, "async-sess-123")
                return mock_response

            middleware = PosthogContextMiddleware(async_get_response)
            middleware.client = Mock()

            request = MockRequest(
                headers={
                    "X-POSTHOG-SESSION-ID": "async-sess-123",
                    "X-Forwarded-For": "192.168.1.1",
                    "User-Agent": "TestAgent/1.0",
                },
                method="POST",
                path="/api/test",
            )

            async def mock_auser():
                return mock_user

            request.auser = mock_auser

            with new_context():
                result = middleware(request)
                response = await result
                self.assertEqual(response, mock_response)

        asyncio.run(run_test())


class TestPosthogContextMiddlewareMinimalFlagCalled(
    _CapturedEventsMixin, unittest.TestCase
):
    """A minimal `$feature_flag_called` event captured while the middleware handles
    a request keeps the visitor's IP and user agent and strips the request URL."""

    @patch("posthog.client.flags")
    def test_minimal_flag_called_keeps_request_ip_and_strips_request_url(
        self, patch_flags
    ):
        patch_flags.return_value = _flags_response(has_experiment=False, gate=True)
        client, captured = self._make_client()

        def get_response(request):
            client.get_feature_flag_result("person-flag", "user-123")
            return Mock()

        middleware = PosthogContextMiddleware(get_response)
        middleware.client = client
        request = MockRequest(
            headers={
                "X-Forwarded-For": "203.0.113.7",
                "User-Agent": "TestAgent/1.0",
            },
            method="POST",
            path="/api/checkout",
            host="api.example.com",
            is_secure=True,
        )

        middleware(request)

        properties = self._flag_called_properties(captured)
        self.assertIs(properties["$feature_flag_has_experiment"], False)
        self.assertEqual(properties["$ip"], "203.0.113.7")
        self.assertEqual(properties["$raw_user_agent"], "TestAgent/1.0")
        for key in (
            "$current_url",
            "$user_agent",
            "$request_method",
            "$request_path",
        ):
            self.assertNotIn(key, properties)


class TestPosthogContextMiddlewareHybrid(unittest.TestCase):
    """Test hybrid middleware behavior with mixed sync/async chains"""

    def test_hybrid_flags_set(self):
        """Test that both capability flags are set"""
        self.assertTrue(PosthogContextMiddleware.sync_capable)
        self.assertTrue(PosthogContextMiddleware.async_capable)

    def test_sync_to_async_routing(self):
        """Test that __call__ routes to __acall__ when async"""

        async def run_test():
            async def async_get_response(request):
                return Mock()

            middleware = PosthogContextMiddleware(async_get_response)

            # Verify routing happens
            request = MockRequest()
            result = middleware(request)

            # Should be a coroutine from __acall__
            self.assertTrue(asyncio.iscoroutine(result))
            await result  # Clean up

        asyncio.run(run_test())

    def test_sync_path_direct_return(self):
        """Test that sync path returns directly without coroutine"""
        mock_response = Mock()

        def sync_get_response(request):
            return mock_response

        middleware = PosthogContextMiddleware(sync_get_response)

        request = MockRequest()
        result = middleware(request)

        # Should NOT be a coroutine
        self.assertFalse(asyncio.iscoroutine(result))
        self.assertEqual(result, mock_response)


class TestCoroutineDetectionWithoutAsgiref(unittest.TestCase):
    @contextmanager
    def _load_fallback(self):
        import builtins
        import importlib
        import warnings

        import posthog.integrations.django as module

        real_import = builtins.__import__

        def import_without_asgiref(name, *args, **kwargs):
            if name.startswith("asgiref"):
                raise ImportError(name)
            return real_import(name, *args, **kwargs)

        self.addCleanup(importlib.reload, module)
        # Python 3.14 warns when asyncio.iscoroutinefunction is called, not when
        # it is imported, so the filter must stay active during the calls.
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            with patch("builtins.__import__", side_effect=import_without_asgiref):
                iscoroutinefunction = importlib.reload(module).iscoroutinefunction
            yield iscoroutinefunction

    def test_detects_async_functions(self):
        async def view(request):
            return request

        with self._load_fallback() as iscoroutinefunction:
            self.assertTrue(iscoroutinefunction(view))
            self.assertFalse(iscoroutinefunction(lambda request: request))

    def test_detects_callables_marked_by_legacy_asgiref(self):
        marker = getattr(asyncio.coroutines, "_is_coroutine", None)
        if marker is None:
            self.skipTest("this Python has no legacy coroutine marker")

        class Handler:
            def __call__(self, request):
                return request

        handler = Handler()
        handler._is_coroutine = marker

        with self._load_fallback() as iscoroutinefunction:
            self.assertTrue(iscoroutinefunction(handler))


if __name__ == "__main__":
    unittest.main()
