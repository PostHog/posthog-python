import json
import socket
import unittest
from datetime import date, datetime, timedelta
from unittest import mock
from uuid import UUID

import pytest
import requests
from freezegun import freeze_time
from parameterized import parameterized

import posthog.request as request_module
from posthog.test.logging_helpers import capture_message_only_logs
from posthog.request import (
    APIError,
    DatetimeSerializer,
    GetResponse,
    KEEP_ALIVE_SOCKET_OPTIONS,
    QuotaLimitError,
    _mask_tokens_in_url,
    determine_server_host,
    disable_connection_reuse,
    enable_keep_alive,
    flags,
    get,
    set_socket_options,
)
from posthog.test.test_utils import TEST_API_KEY


@pytest.mark.parametrize(
    "url, expected",
    [
        # Token with params after - masks keeping first 10 chars
        (
            "https://example.com/api/flags?token=phc_abc123xyz789&send_cohorts",
            "https://example.com/api/flags?token=phc_abc123...&send_cohorts",
        ),
        # Token at end of URL
        (
            "https://example.com/api/flags?token=phc_abc123xyz789",
            "https://example.com/api/flags?token=phc_abc123...",
        ),
        # No token - unchanged
        (
            "https://example.com/api/flags?other=value",
            "https://example.com/api/flags?other=value",
        ),
        # Short token (<10 chars) - unchanged
        (
            "https://example.com/api/flags?token=short",
            "https://example.com/api/flags?token=short",
        ),
        # Exactly 10 char token - gets ellipsis
        (
            "https://example.com/api/flags?token=1234567890",
            "https://example.com/api/flags?token=1234567890...",
        ),
    ],
)
def test_mask_tokens_in_url(url, expected):
    assert _mask_tokens_in_url(url) == expected


@pytest.mark.parametrize(
    "key, expected_present",
    [
        ("sent_at", True),
        ("sentAt", False),
    ],
)
def test_post_sends_snake_case_sent_at(key, expected_present):
    mock_response = requests.Response()
    mock_response.status_code = 200
    mock_session = mock.MagicMock()
    mock_session.post.return_value = mock_response

    request_module.post(
        TEST_API_KEY,
        host="https://test.posthog.com",
        path="/batch/",
        session=mock_session,
        batch=[],
    )

    data = json.loads(mock_session.post.call_args.kwargs["data"])
    assert (key in data) is expected_present
    if key == "sent_at":
        assert datetime.fromisoformat(data[key]).utcoffset() == timedelta(0)


def test_post_sends_project_api_key_field():
    mock_response = requests.Response()
    mock_response.status_code = 200
    mock_session = mock.MagicMock()
    mock_session.post.return_value = mock_response

    request_module.post(
        TEST_API_KEY,
        host="https://test.posthog.com",
        path="/batch/",
        session=mock_session,
        batch=[],
    )

    data = json.loads(mock_session.post.call_args.kwargs["data"])
    assert data["api_key"] == TEST_API_KEY
    assert "token" not in data


def test_message_only_debug_logs_include_posthog_prefix():
    mock_response = requests.Response()
    mock_response.status_code = 200
    mock_session = mock.MagicMock()
    mock_session.post.return_value = mock_response

    with capture_message_only_logs() as logs:
        request_module.post(
            TEST_API_KEY,
            host="https://test.posthog.com",
            path="/batch/",
            session=mock_session,
            batch=[],
        )

    assert logs.getvalue().splitlines() == [
        mock.ANY,
        "[PostHog] data uploaded successfully",
    ]
    assert logs.getvalue().splitlines()[0].startswith("[PostHog] making request: ")


class TestRequests(unittest.TestCase):
    def test_post_without_path_preserves_type_error(self):
        mock_session = mock.MagicMock()

        with self.assertRaises(TypeError):
            request_module.post(
                TEST_API_KEY,
                host="https://test.posthog.com",
                session=mock_session,
            )

        mock_session.post.assert_not_called()

    def test_post_sends_string_payload(self):
        mock_response = requests.Response()
        mock_response.status_code = 200
        mock_session = mock.MagicMock()
        mock_session.post.return_value = mock_response

        request_module.post(
            TEST_API_KEY,
            host="https://test.posthog.com",
            path="/batch/",
            session=mock_session,
            batch=[],
        )

        mock_session.post.assert_called_once()
        url = mock_session.post.call_args.args[0]
        data = mock_session.post.call_args.kwargs["data"]
        self.assertEqual(url, "https://test.posthog.com/batch/")
        self.assertIsInstance(data, str)

    def test_datetime_serialization(self):
        data = {"created": datetime(2012, 3, 4, 5, 6, 7, 891011)}
        result = json.dumps(data, cls=DatetimeSerializer)
        self.assertEqual(result, '{"created": "2012-03-04T05:06:07.891011"}')

    def test_date_serialization(self):
        today = date.today()
        data = {"created": today}
        result = json.dumps(data, cls=DatetimeSerializer)
        expected = '{"created": "%s"}' % today.isoformat()
        self.assertEqual(result, expected)

    def test_uuid_serialization(self):
        data = {"id": UUID("12345678-1234-5678-1234-567812345678")}
        result = json.dumps(data, cls=DatetimeSerializer)
        self.assertEqual(result, '{"id": "12345678-1234-5678-1234-567812345678"}')

    def test_quota_limited_flags_response(self):
        mock_response = requests.Response()
        mock_response.status_code = 200
        mock_response._content = json.dumps(
            {
                "quotaLimited": ["feature_flags"],
                "featureFlags": {},
                "featureFlagPayloads": {},
                "errorsWhileComputingFlags": False,
            }
        ).encode("utf-8")

        with mock.patch(
            "posthog.request._flags_session.post", return_value=mock_response
        ):
            with self.assertRaises(QuotaLimitError) as cm:
                flags("fake_key", "fake_host")

            self.assertEqual(cm.exception.status, 200)
            self.assertEqual(cm.exception.message, "Feature flags quota limited")

    def test_normal_flags_response(self):
        mock_response = requests.Response()
        mock_response.status_code = 200
        mock_response._content = json.dumps(
            {
                "featureFlags": {"flag1": True},
                "featureFlagPayloads": {},
                "errorsWhileComputingFlags": False,
            }
        ).encode("utf-8")

        with mock.patch(
            "posthog.request._flags_session.post", return_value=mock_response
        ):
            response = flags("fake_key", "fake_host")
            self.assertEqual(response["featureFlags"], {"flag1": True})


class TestGet(unittest.TestCase):
    """Unit tests for the get() function HTTP-level behavior."""

    @mock.patch("posthog.request._session.get")
    def test_get_returns_data_and_etag(self, mock_get):
        """Test that get() returns GetResponse with data and etag from headers."""
        mock_response = requests.Response()
        mock_response.status_code = 200
        mock_response.headers["ETag"] = '"abc123"'
        mock_response._content = json.dumps({"flags": [{"key": "test-flag"}]}).encode(
            "utf-8"
        )
        mock_get.return_value = mock_response

        response = get("api_key", "/test-url", host="https://example.com")

        self.assertIsInstance(response, GetResponse)
        self.assertEqual(response.data, {"flags": [{"key": "test-flag"}]})
        self.assertEqual(response.etag, '"abc123"')
        self.assertFalse(response.not_modified)

    @mock.patch("posthog.request._session.get")
    def test_get_sends_if_none_match_header_when_etag_provided(self, mock_get):
        """Test that If-None-Match header is sent when etag parameter is provided."""
        mock_response = requests.Response()
        mock_response.status_code = 200
        mock_response.headers["ETag"] = '"new-etag"'
        mock_response._content = json.dumps({"flags": []}).encode("utf-8")
        mock_get.return_value = mock_response

        get("api_key", "/test-url", host="https://example.com", etag='"previous-etag"')

        call_kwargs = mock_get.call_args[1]
        self.assertEqual(call_kwargs["headers"]["If-None-Match"], '"previous-etag"')

    @mock.patch("posthog.request._session.get")
    def test_get_does_not_send_if_none_match_when_no_etag(self, mock_get):
        """Test that If-None-Match header is not sent when no etag provided."""
        mock_response = requests.Response()
        mock_response.status_code = 200
        mock_response._content = json.dumps({"flags": []}).encode("utf-8")
        mock_get.return_value = mock_response

        get("api_key", "/test-url", host="https://example.com")

        call_kwargs = mock_get.call_args[1]
        self.assertNotIn("If-None-Match", call_kwargs["headers"])

    @mock.patch("posthog.request._session.get")
    def test_get_handles_304_not_modified(self, mock_get):
        """Test that 304 Not Modified response returns not_modified=True with no data."""
        mock_response = requests.Response()
        mock_response.status_code = 304
        mock_response.headers["ETag"] = '"unchanged-etag"'
        mock_get.return_value = mock_response

        response = get(
            "api_key", "/test-url", host="https://example.com", etag='"unchanged-etag"'
        )

        self.assertIsInstance(response, GetResponse)
        self.assertIsNone(response.data)
        self.assertEqual(response.etag, '"unchanged-etag"')
        self.assertTrue(response.not_modified)

    @mock.patch("posthog.request._session.get")
    def test_get_304_without_etag_header_uses_request_etag(self, mock_get):
        """Test that 304 response without ETag header falls back to request etag."""
        mock_response = requests.Response()
        mock_response.status_code = 304
        # Server doesn't return ETag header on 304
        mock_get.return_value = mock_response

        response = get(
            "api_key", "/test-url", host="https://example.com", etag='"original-etag"'
        )

        self.assertTrue(response.not_modified)
        self.assertEqual(response.etag, '"original-etag"')

    @mock.patch("posthog.request._session.get")
    def test_get_200_without_etag_header(self, mock_get):
        """Test that 200 response without ETag header returns None for etag."""
        mock_response = requests.Response()
        mock_response.status_code = 200
        mock_response._content = json.dumps({"flags": []}).encode("utf-8")
        # No ETag header
        mock_get.return_value = mock_response

        response = get("api_key", "/test-url", host="https://example.com")

        self.assertFalse(response.not_modified)
        self.assertIsNone(response.etag)
        self.assertEqual(response.data, {"flags": []})

    @mock.patch("posthog.request._session.get")
    def test_get_error_response_raises_api_error(self, mock_get):
        """Test that error responses raise APIError."""
        mock_response = requests.Response()
        mock_response.status_code = 401
        mock_response._content = json.dumps({"detail": "Unauthorized"}).encode("utf-8")
        mock_get.return_value = mock_response

        with self.assertRaises(APIError) as ctx:
            get("bad_key", "/test-url", host="https://example.com")

        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.message, "Unauthorized")

    @mock.patch("posthog.request._session.get")
    def test_get_sends_authorization_header(self, mock_get):
        """Test that Authorization header is sent with Bearer token."""
        mock_response = requests.Response()
        mock_response.status_code = 200
        mock_response._content = json.dumps({}).encode("utf-8")
        mock_get.return_value = mock_response

        get("my-api-key", "/test-url", host="https://example.com")

        call_kwargs = mock_get.call_args[1]
        self.assertEqual(call_kwargs["headers"]["Authorization"], "Bearer my-api-key")

    @mock.patch("posthog.request._session.get")
    def test_get_sends_user_agent_header(self, mock_get):
        """Test that User-Agent header is sent."""
        mock_response = requests.Response()
        mock_response.status_code = 200
        mock_response._content = json.dumps({}).encode("utf-8")
        mock_get.return_value = mock_response

        get("api_key", "/test-url", host="https://example.com")

        call_kwargs = mock_get.call_args[1]
        self.assertIn("User-Agent", call_kwargs["headers"])
        self.assertTrue(
            call_kwargs["headers"]["User-Agent"].startswith("posthog-python/")
        )

    @mock.patch("posthog.request._session.get")
    def test_get_passes_timeout(self, mock_get):
        """Test that timeout parameter is passed to the request."""
        mock_response = requests.Response()
        mock_response.status_code = 200
        mock_response._content = json.dumps({}).encode("utf-8")
        mock_get.return_value = mock_response

        get("api_key", "/test-url", host="https://example.com", timeout=30)

        call_kwargs = mock_get.call_args[1]
        self.assertEqual(call_kwargs["timeout"], 30)

    @mock.patch("posthog.request._session.get")
    def test_get_constructs_full_url(self, mock_get):
        """Test that host and url are combined correctly."""
        mock_response = requests.Response()
        mock_response.status_code = 200
        mock_response._content = json.dumps({}).encode("utf-8")
        mock_get.return_value = mock_response

        get("api_key", "/api/flags", host="https://example.com")

        call_args = mock_get.call_args[0]
        self.assertEqual(call_args[0], "https://example.com/api/flags")

    @mock.patch("posthog.request._session.get")
    def test_get_removes_trailing_slash_from_host(self, mock_get):
        """Test that trailing slash is removed from host."""
        mock_response = requests.Response()
        mock_response.status_code = 200
        mock_response._content = json.dumps({}).encode("utf-8")
        mock_get.return_value = mock_response

        get("api_key", "/api/flags", host="https://example.com/")

        call_args = mock_get.call_args[0]
        self.assertEqual(call_args[0], "https://example.com/api/flags")


@pytest.mark.parametrize(
    "host, expected",
    [
        ("https://t.posthog.com", "https://t.posthog.com"),
        ("https://t.posthog.com/", "https://t.posthog.com/"),
        ("t.posthog.com", "t.posthog.com"),
        ("t.posthog.com/", "t.posthog.com/"),
        ("https://us.posthog.com.rg.proxy.com", "https://us.posthog.com.rg.proxy.com"),
        ("app.posthog.com", "app.posthog.com"),
        ("eu.posthog.com", "eu.posthog.com"),
        ("https://app.posthog.com", "https://us.i.posthog.com"),
        ("https://eu.posthog.com", "https://eu.i.posthog.com"),
        ("https://us.posthog.com", "https://us.i.posthog.com"),
        ("https://app.posthog.com/", "https://us.i.posthog.com"),
        ("https://eu.posthog.com/", "https://eu.i.posthog.com"),
        ("https://us.posthog.com/", "https://us.i.posthog.com"),
        (" \nhttps://eu.posthog.com/\t ", "https://eu.i.posthog.com"),
        # The same Cloud origin spelled differently still routes to ingestion:
        # hostnames are case-insensitive and :443 is the default https port.
        ("https://US.POSTHOG.COM", "https://us.i.posthog.com"),
        ("HTTPS://eu.posthog.com", "https://eu.i.posthog.com"),
        ("https://eu.posthog.com:443/", "https://eu.i.posthog.com"),
        ("https://us.i.posthog.com/", "https://us.i.posthog.com"),
        ("https://us.i.posthog.com:443", "https://us.i.posthog.com"),
        # Non-origin spellings (path, credentials, query, fragment, non-default
        # port, non-https, or invalid port) are kept as configured without raising.
        ("https://us.posthog.com//", "https://us.posthog.com//"),
        ("https://us.posthog.com/custom", "https://us.posthog.com/custom"),
        ("https://us.posthog.com:8443", "https://us.posthog.com:8443"),
        ("http://us.posthog.com", "http://us.posthog.com"),
        ("https://user:pass@us.posthog.com", "https://user:pass@us.posthog.com"),
        ("https://us.posthog.com?a=1", "https://us.posthog.com?a=1"),
        ("https://us.posthog.com#frag", "https://us.posthog.com#frag"),
        ("https://us.posthog.com:notaport", "https://us.posthog.com:notaport"),
        (" \n\t ", "https://us.i.posthog.com"),
        (None, "https://us.i.posthog.com"),
    ],
)
def test_routing_to_custom_host(host, expected):
    assert determine_server_host(host) == expected


def test_enable_keep_alive_sets_socket_options():
    try:
        enable_keep_alive()
        for session in (
            request_module._get_session(),
            request_module._get_flags_session(),
            request_module._get_capture_session(),
        ):
            adapter = session.get_adapter("https://example.com")
            assert adapter.socket_options == KEEP_ALIVE_SOCKET_OPTIONS
    finally:
        set_socket_options(None)


def test_set_socket_options_clears_with_none():
    try:
        enable_keep_alive()
        set_socket_options(None)
        from posthog.request import _session

        adapter = _session.get_adapter("https://example.com")
        assert adapter.socket_options is None
    finally:
        set_socket_options(None)


def test_disable_connection_reuse_creates_fresh_sessions():
    try:
        disable_connection_reuse()
        session1 = request_module._get_session()
        session2 = request_module._get_session()
        assert session1 is not session2
    finally:
        request_module._pooling_enabled = True


def test_set_socket_options_is_idempotent():
    try:
        enable_keep_alive()
        session1 = request_module._session
        enable_keep_alive()
        session2 = request_module._session
        assert session1 is session2
    finally:
        set_socket_options(None)


class TestFlagsSession(unittest.TestCase):
    """Tests for flags session configuration."""

    @parameterized.expand(
        [
            ("flags", request_module._get_flags_session),
            ("capture", request_module._get_capture_session),
        ]
    )
    def test_session_disables_adapter_retries(self, _name, get_session):
        adapter = get_session().get_adapter("https://test.posthog.com")
        retry = adapter.max_retries

        self.assertEqual(retry.total, 0)
        self.assertEqual(retry.connect, 0)
        self.assertEqual(retry.read, 0)
        self.assertEqual(retry.status, 0)

    @mock.patch("posthog.request._get_flags_session")
    def test_flags_uses_flags_session(self, mock_get_flags_session):
        """flags() uses the dedicated flags session, not the general session."""
        mock_response = requests.Response()
        mock_response.status_code = 200
        mock_response._content = json.dumps(
            {
                "featureFlags": {"test-flag": True},
                "featureFlagPayloads": {},
                "errorsWhileComputingFlags": False,
            }
        ).encode("utf-8")

        mock_session = mock.MagicMock()
        mock_session.post.return_value = mock_response
        mock_get_flags_session.return_value = mock_session

        result = flags("test-key", "https://test.posthog.com", distinct_id="user123")

        self.assertEqual(result["featureFlags"]["test-flag"], True)
        mock_get_flags_session.assert_called_once()
        mock_session.post.assert_called_once()

    @mock.patch("posthog.request._get_flags_session")
    def test_flags_sends_uuid_inputs_as_strings(self, mock_get_flags_session):
        mock_response = requests.Response()
        mock_response.status_code = 200
        mock_response._content = json.dumps(
            {"flags": {}, "errorsWhileComputingFlags": False}
        ).encode("utf-8")
        mock_session = mock.MagicMock()
        mock_session.post.return_value = mock_response
        mock_get_flags_session.return_value = mock_session
        user_id = UUID("12345678-1234-5678-1234-567812345678")
        company_id = UUID("87654321-4321-8765-4321-876543218765")

        flags(
            "test-key",
            "https://test.posthog.com",
            distinct_id=user_id,
            groups={"company": company_id},
            person_properties={"account_id": user_id},
        )

        body = json.loads(mock_session.post.call_args.kwargs["data"])
        self.assertEqual(body["distinct_id"], str(user_id))
        self.assertEqual(body["groups"], {"company": str(company_id)})
        self.assertEqual(body["person_properties"], {"account_id": str(user_id)})

    @mock.patch("posthog.request._get_flags_session")
    def test_flags_no_retry_on_quota_limit(self, mock_get_flags_session):
        """flags() raises QuotaLimitError without retrying (at application level)."""
        mock_response = requests.Response()
        mock_response.status_code = 200
        mock_response._content = json.dumps(
            {
                "quotaLimited": ["feature_flags"],
                "featureFlags": {},
                "featureFlagPayloads": {},
                "errorsWhileComputingFlags": False,
            }
        ).encode("utf-8")

        mock_session = mock.MagicMock()
        mock_session.post.return_value = mock_response
        mock_get_flags_session.return_value = mock_session

        with self.assertRaises(QuotaLimitError):
            flags("test-key", "https://test.posthog.com", distinct_id="user123")

        # QuotaLimitError is raised after response is received, not retried
        self.assertEqual(mock_session.post.call_count, 1)


class TestFlagsRetries(unittest.TestCase):
    """Tests for /flags retry behavior."""

    @mock.patch("posthog.request.time.sleep")
    @mock.patch("posthog.request._get_flags_session")
    def test_flags_retries_transport_errors_once_by_default(
        self, mock_get_flags_session, mock_sleep
    ):
        mock_response = requests.Response()
        mock_response.status_code = 200
        mock_response._content = json.dumps(
            {
                "featureFlags": {"test-flag": True},
                "featureFlagPayloads": {},
                "errorsWhileComputingFlags": False,
            }
        ).encode("utf-8")

        mock_session = mock.MagicMock()
        mock_session.post.side_effect = [
            requests.exceptions.ConnectionError("connection failed"),
            mock_response,
        ]
        mock_get_flags_session.return_value = mock_session

        response = flags("test-key", "https://test.posthog.com", distinct_id="user123")

        self.assertEqual(response["featureFlags"], {"test-flag": True})
        self.assertEqual(mock_session.post.call_count, 2)
        mock_sleep.assert_called_once_with(0.3)

    @mock.patch("posthog.request.time.sleep")
    def test_flags_does_not_retry_refused_connection(self, mock_sleep):
        # Bind and close a socket so the port refuses connections.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

        with mock.patch("posthog.request.post", wraps=request_module.post) as mock_post:
            with self.assertRaises(requests.exceptions.ConnectionError):
                flags(
                    "test-key",
                    f"http://127.0.0.1:{port}",
                    max_retries=2,
                    distinct_id="user123",
                )

        self.assertEqual(mock_post.call_count, 1)
        mock_sleep.assert_not_called()

    @mock.patch("posthog.request.time.sleep")
    @mock.patch("posthog.request._get_flags_session")
    def test_flags_retries_when_handling_an_unrelated_refused_connection(
        self, mock_get_flags_session, mock_sleep
    ):
        mock_response = requests.Response()
        mock_response.status_code = 200
        mock_response._content = json.dumps(
            {
                "featureFlags": {"test-flag": True},
                "featureFlagPayloads": {},
                "errorsWhileComputingFlags": False,
            }
        ).encode("utf-8")

        mock_session = mock.MagicMock()
        mock_session.post.side_effect = [
            requests.exceptions.Timeout("timed out"),
            mock_response,
        ]
        mock_get_flags_session.return_value = mock_session

        # The application evaluates flags while handling its own refused
        # connection, so the timeout inherits that error as its __context__.
        try:
            raise ConnectionRefusedError("database is down")
        except ConnectionRefusedError:
            response = flags(
                "test-key", "https://test.posthog.com", distinct_id="user123"
            )

        self.assertEqual(response["featureFlags"], {"test-flag": True})
        self.assertEqual(mock_session.post.call_count, 2)
        mock_sleep.assert_called_once_with(0.3)

    @mock.patch("posthog.request.time.sleep")
    @mock.patch("posthog.request._get_flags_session")
    def test_flags_retry_count_zero_disables_retries(
        self, mock_get_flags_session, mock_sleep
    ):
        mock_session = mock.MagicMock()
        mock_session.post.side_effect = requests.exceptions.Timeout("timed out")
        mock_get_flags_session.return_value = mock_session

        with self.assertRaises(requests.exceptions.Timeout):
            flags(
                "test-key",
                "https://test.posthog.com",
                max_retries=0,
                distinct_id="user123",
            )

        self.assertEqual(mock_session.post.call_count, 1)
        mock_sleep.assert_not_called()

    @mock.patch("posthog.request.time.sleep")
    @mock.patch("posthog.request._get_flags_session")
    def test_flags_retry_delay_starts_at_300ms_and_doubles(
        self, mock_get_flags_session, mock_sleep
    ):
        mock_response = requests.Response()
        mock_response.status_code = 200
        mock_response._content = json.dumps(
            {
                "featureFlags": {"test-flag": True},
                "featureFlagPayloads": {},
                "errorsWhileComputingFlags": False,
            }
        ).encode("utf-8")

        mock_session = mock.MagicMock()
        mock_session.post.side_effect = [
            requests.exceptions.ConnectionError("connection failed"),
            requests.exceptions.Timeout("timed out"),
            mock_response,
        ]
        mock_get_flags_session.return_value = mock_session

        response = flags(
            "test-key",
            "https://test.posthog.com",
            max_retries=2,
            distinct_id="user123",
        )

        self.assertEqual(response["featureFlags"], {"test-flag": True})
        self.assertEqual(mock_session.post.call_count, 3)
        self.assertEqual(
            [call.args[0] for call in mock_sleep.call_args_list], [0.3, 0.6]
        )

    @parameterized.expand([(502,), (504,)])
    def test_flags_retries_contract_http_status_errors(self, status_code):
        retry_response = requests.Response()
        retry_response.status_code = status_code
        retry_response._content = b'{"detail": "transient error"}'

        success_response = requests.Response()
        success_response.status_code = 200
        success_response._content = json.dumps(
            {
                "featureFlags": {f"transient-{status_code}-flag": True},
                "featureFlagPayloads": {},
                "errorsWhileComputingFlags": False,
            }
        ).encode("utf-8")

        mock_session = mock.MagicMock()
        mock_session.post.side_effect = [retry_response, success_response]

        with (
            mock.patch("posthog.request._get_flags_session", return_value=mock_session),
            mock.patch("posthog.request.time.sleep") as mock_sleep,
        ):
            response = flags(
                "test-key", "https://test.posthog.com", distinct_id="user123"
            )

        self.assertEqual(
            response["featureFlags"], {f"transient-{status_code}-flag": True}
        )
        self.assertEqual(mock_session.post.call_count, 2)
        mock_sleep.assert_called_once_with(0.3)

    @parameterized.expand([(408,), (429,), (500,), (503,)])
    def test_flags_does_not_retry_other_http_status_errors(self, status_code):
        mock_response = requests.Response()
        mock_response.status_code = status_code
        mock_response._content = b'{"detail": "Service unavailable"}'

        mock_session = mock.MagicMock()
        mock_session.post.return_value = mock_response

        with mock.patch(
            "posthog.request._get_flags_session", return_value=mock_session
        ):
            with self.assertRaises(APIError) as cm:
                flags("test-key", "https://test.posthog.com", distinct_id="user123")

        self.assertEqual(cm.exception.status, status_code)
        self.assertEqual(mock_session.post.call_count, 1)


def test_post_serializes_non_finite_floats_as_null():
    mock_response = requests.Response()
    mock_response.status_code = 200
    mock_session = mock.MagicMock()
    mock_session.post.return_value = mock_response

    request_module.post(
        TEST_API_KEY,
        host="https://test.posthog.com",
        path="/batch/",
        session=mock_session,
        batch=[
            {
                "event": "score_computed",
                "distinct_id": "user-1",
                "properties": {
                    "score": float("inf"),
                    "nested": [float("nan"), {"depth": float("-inf")}],
                    "ok": 1.5,
                },
            }
        ],
    )

    raw = mock_session.post.call_args.kwargs["data"]
    # Bare Infinity/NaN tokens are not valid JSON; a strict parser must accept the body.
    data = json.loads(
        raw, parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x))
    )
    props = data["batch"][0]["properties"]
    assert props["score"] is None
    assert props["nested"] == [None, {"depth": None}]
    assert props["ok"] == 1.5


@pytest.mark.parametrize("allow_nan", [False, True])
@pytest.mark.parametrize(
    "body, expected",
    [
        (
            {"n": 1.5, "s": "x", "b": True, "none": None, "t": (1, 2.5)},
            '{"n": 1.5, "s": "x", "b": true, "none": null, "t": [1, 2.5]}',
        ),
        (
            {"n": float("nan"), "l": [float("inf"), (float("-inf"), 2.5)]},
            '{"n": null, "l": [null, [null, 2.5]]}',
        ),
        (
            {float("inf"): 1, float("nan"): 2, "nested": {float("-inf"): 3}},
            '{"Infinity": 1, "NaN": 2, "nested": {"-Infinity": 3}}',
        ),
        (
            {float("nan"): 1, float("nan"): 2, "Infinity": "a", float("inf"): "b"},
            '{"NaN": 2, "Infinity": "b"}',
        ),
        (
            {float("inf"): float("nan")},
            '{"Infinity": null}',
        ),
    ],
)
def test_datetime_serializer_writes_non_finite_floats_as_null(
    body, expected, allow_nan
):
    assert json.dumps(body, cls=DatetimeSerializer, allow_nan=allow_nan) == expected


def test_datetime_serializer_copies_only_events_with_non_finite_floats():
    with mock.patch.object(
        request_module,
        "_replace_non_finite_floats",
        wraps=request_module._replace_non_finite_floats,
    ) as copy:
        json.dumps({"n": [1.5]}, cls=DatetimeSerializer, allow_nan=False)
        copy.assert_not_called()
        json.dumps({1.5: "ok"}, cls=DatetimeSerializer, allow_nan=False)
        copy.assert_not_called()
        json.dumps({"n": [float("nan")]}, cls=DatetimeSerializer, allow_nan=False)
        copy.assert_called()


@pytest.mark.parametrize(
    "header_value, expected",
    [
        ("12", 12.0),
        ("0", 0.0),
        ("-5", 0.0),
        ("nan", None),
        ("NaN", None),
        ("inf", None),
        ("-inf", None),
        ("not-a-date", None),
    ],
)
def test_retry_after_parsers_clamp_negative_and_reject_non_finite(
    header_value, expected
):
    from posthog.capture_send import _parse_retry_after
    from posthog.request import _response_retry_after

    res = requests.Response()
    res.headers["Retry-After"] = header_value

    assert _parse_retry_after(header_value) == expected
    assert _response_retry_after(res) == expected


def test_retry_after_parsers_accept_rfc5322_negative_zero_utc_offset():
    from posthog.capture_send import _parse_retry_after
    from posthog.request import _response_retry_after

    # RFC 5322 "-0000" yields a naive datetime from email.utils.parsedate_to_datetime.
    header_value = "Wed, 21 Oct 2026 07:28:00 -0000"
    res = requests.Response()
    res.headers["Retry-After"] = header_value

    with freeze_time("2026-10-21T07:27:30Z"):
        assert _parse_retry_after(header_value) == 30.0
        assert _response_retry_after(res) == 30.0


@pytest.mark.parametrize(
    "header_value",
    [
        "Wed, 21 Oct 2026 07:28:00 +9999999999999",
        "1 Jan 9999999999999999999999 00:00:00 GMT",
    ],
)
def test_retry_after_parsers_handle_overflow_dates(header_value):
    from posthog.capture_send import _parse_retry_after
    from posthog.request import _response_retry_after

    res = requests.Response()
    res.headers["Retry-After"] = header_value

    assert _parse_retry_after(header_value) is None
    assert _response_retry_after(res) is None


@pytest.mark.parametrize("exc_cls", [OverflowError, IndexError])
def test_retry_after_parsers_catch_overflow_and_index_error(exc_cls):
    from posthog.capture_send import _parse_retry_after
    from posthog.request import _response_retry_after

    res = requests.Response()
    res.headers["Retry-After"] = "Wed, 21 Oct 2026 07:28:00 GMT"

    with mock.patch("posthog.request.parsedate_to_datetime", side_effect=exc_cls):
        assert _parse_retry_after(res.headers["Retry-After"]) is None
        assert _response_retry_after(res) is None


def test_process_response_sanitizes_non_finite_retry_after():
    res = requests.Response()
    res.status_code = 429
    res.headers["Retry-After"] = "inf"
    res._content = b'{"detail": "rate limited"}'

    with pytest.raises(APIError) as exc_info:
        request_module._process_response(res, "ok")

    assert exc_info.value.retry_after is None


def test_parse_v1_response_sanitizes_non_finite_retry_after():
    from posthog.capture_send import _parse_v1_response

    res = requests.Response()
    res.status_code = 429
    res.headers["Retry-After"] = "inf"
    res._content = b'{"error": "rate limited"}'

    parsed = _parse_v1_response(res)
    assert parsed.retry_after is None
