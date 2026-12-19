from __future__ import annotations

import json
import logging
import socket
import subprocess
import sys
from unittest import mock
from uuid import UUID

import httpx
import pytest

from posthog._async_request import (
    _build_client,
    _process_response,
    async_flags,
    async_remote_config,
)
from posthog.request import APIError

if sys.version_info < (3, 11):
    from exceptiongroup import ExceptionGroup


class FakeResponse:
    def __init__(self, status_code=200, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {"ok": True}
        self.headers = headers or {}
        self.text = str(self._payload)

    def json(self):
        return self._payload


class FakeAsyncClient:
    def __init__(self, response=None):
        self.responses = (
            list(response)
            if isinstance(response, list)
            else [response or FakeResponse()]
        )
        self.calls = []
        self.closed = False

    async def post(self, *args, **kwargs):
        self.calls.append(("post", args, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    async def get(self, *args, **kwargs):
        self.calls.append(("get", args, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    async def aclose(self):
        self.closed = True


def test_import_posthog_does_not_require_async_extra():
    script = """
import builtins
original_import = builtins.__import__
def blocked_import(name, *args, **kwargs):
    if name == 'httpx' or name.startswith('httpx.'):
        raise ImportError('httpx intentionally unavailable')
    return original_import(name, *args, **kwargs)
builtins.__import__ = blocked_import
import posthog
assert posthog.Client
assert posthog.Posthog
assert posthog.AsyncClient
"""
    subprocess.run([sys.executable, "-c", script], check=True)


def test_build_client_scopes_requests_to_host_without_following_redirects():
    with mock.patch("posthog._async_request.httpx.AsyncClient") as async_client:
        _build_client("https://example.com/")
    async_client.assert_called_once_with(
        base_url="https://example.com", follow_redirects=False
    )


@pytest.mark.asyncio
async def test_async_flags_sends_v2_request_payload():
    client = FakeAsyncClient(FakeResponse(200, {"flags": {}}))

    result = await async_flags(
        "project-key",
        "https://example.com",
        timeout=3,
        max_retries=1,
        client=client,
        distinct_id="user-1",
        groups={"company": "company-1"},
    )

    assert result == {"flags": {}}
    _, args, kwargs = client.calls[0]
    assert args == ("/flags/?v=4",)
    payload = json.loads(kwargs["content"])
    assert payload["token"] == "project-key"
    assert "api_key" not in payload
    assert payload["distinct_id"] == "user-1"
    assert payload["groups"] == {"company": "company-1"}
    assert "sent_at" in payload
    assert "Authorization" not in kwargs["headers"]


@pytest.mark.asyncio
async def test_async_flags_sends_uuid_inputs_as_strings():
    client = FakeAsyncClient(FakeResponse(200, {"flags": {}}))
    user_id = UUID("12345678-1234-5678-1234-567812345678")
    company_id = UUID("87654321-4321-8765-4321-876543218765")

    await async_flags(
        "project-key",
        "https://example.com",
        timeout=3,
        max_retries=0,
        client=client,
        distinct_id=user_id,
        groups={"company": company_id},
    )

    _, _, kwargs = client.calls[0]
    payload = json.loads(kwargs["content"])
    assert payload["distinct_id"] == str(user_id)
    assert payload["groups"] == {"company": str(company_id)}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("transient_statuses", "expected_delays"),
    [
        ([502], [0.3]),
        ([502, 504], [0.3, 0.6]),
    ],
)
async def test_async_flags_retries_contract_statuses_until_success(
    transient_statuses, expected_delays
):
    client = FakeAsyncClient(
        [
            *(
                FakeResponse(status, {"detail": "temporary"})
                for status in transient_statuses
            ),
            FakeResponse(200, {"flags": {}}),
        ]
    )

    with mock.patch("posthog._async_request.asyncio.sleep") as sleep:
        await async_flags(
            "project-key",
            "https://example.com",
            timeout=3,
            max_retries=len(transient_statuses),
            client=client,
            distinct_id="user-1",
        )

    assert len(client.calls) == len(transient_statuses) + 1
    assert [call.args[0] for call in sleep.await_args_list] == expected_delays


@pytest.mark.asyncio
@pytest.mark.parametrize("owns_client", [False, True])
async def test_async_flags_does_not_retry_refused_connection(owns_client):
    transport_error = httpx.ConnectError("All connection attempts failed")
    transport_error.__cause__ = ConnectionRefusedError("Connection refused")
    client = FakeAsyncClient([transport_error, FakeResponse(200, {"flags": {}})])

    with (
        mock.patch("posthog._async_request._build_client", return_value=client),
        mock.patch("posthog._async_request.asyncio.sleep") as sleep,
        pytest.raises(httpx.ConnectError) as raised,
    ):
        await async_flags(
            "project-key",
            "https://example.com",
            timeout=3,
            max_retries=2,
            client=None if owns_client else client,
            distinct_id="user-1",
        )

    assert raised.value is transport_error
    assert len(client.calls) == 1
    sleep.assert_not_awaited()
    assert client.closed is owns_client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "address_errors, expected_calls",
    [
        ([ConnectionRefusedError(), ConnectionRefusedError()], 1),
        ([ConnectionRefusedError(), TimeoutError()], 2),
        ([TimeoutError(), ConnectionRefusedError()], 2),
    ],
)
async def test_async_flags_only_stops_retrying_when_every_address_refuses(
    address_errors, expected_calls
):
    os_error = OSError("All connection attempts failed")
    os_error.__cause__ = ExceptionGroup("multiple connection failures", address_errors)
    transport_error = httpx.ConnectError("All connection attempts failed")
    transport_error.__cause__ = os_error
    client = FakeAsyncClient([transport_error, transport_error])

    with (
        mock.patch("posthog._async_request.asyncio.sleep"),
        pytest.raises(httpx.ConnectError),
    ):
        await async_flags(
            "project-key",
            "https://example.com",
            timeout=3,
            max_retries=1,
            client=client,
            distinct_id="user-1",
        )

    assert len(client.calls) == expected_calls


@pytest.mark.asyncio
async def test_async_flags_does_not_retry_refused_localhost():
    # Bind and close a socket so the port refuses connections.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    async with httpx.AsyncClient(
        base_url=f"http://localhost:{port}", trust_env=False
    ) as client:
        with (
            mock.patch("posthog._async_request.asyncio.sleep") as sleep,
            pytest.raises(httpx.ConnectError),
        ):
            await async_flags(
                "project-key",
                f"http://localhost:{port}",
                timeout=3,
                max_retries=2,
                client=client,
                distinct_id="user-1",
            )

    sleep.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transport_error",
    [
        httpx.ConnectError("DNS lookup failed"),
        httpx.ConnectError("TLS handshake failed"),
        httpx.ReadTimeout("Read timed out"),
        httpx.ReadError("Connection reset"),
    ],
)
async def test_async_flags_retries_while_handling_unrelated_refusal(transport_error):
    client = FakeAsyncClient([transport_error, FakeResponse(200, {"flags": {}})])

    with mock.patch("posthog._async_request.asyncio.sleep") as sleep:
        try:
            raise ConnectionRefusedError("An unrelated application connection")
        except ConnectionRefusedError:
            result = await async_flags(
                "project-key",
                "https://example.com",
                timeout=3,
                max_retries=1,
                client=client,
                distinct_id="user-1",
            )

    assert result == {"flags": {}}
    assert len(client.calls) == 2
    sleep.assert_awaited_once_with(0.3)


@pytest.mark.asyncio
async def test_async_flags_retries_remote_disconnect_then_succeeds():
    client = FakeAsyncClient(
        [
            httpx.RemoteProtocolError("server disconnected"),
            FakeResponse(200, {"flags": {}}),
        ]
    )

    with mock.patch("posthog._async_request.asyncio.sleep") as sleep:
        result = await async_flags(
            "project-key",
            "https://example.com",
            timeout=3,
            max_retries=1,
            client=client,
            distinct_id="user-1",
        )

    assert result == {"flags": {}}
    assert len(client.calls) == 2
    sleep.assert_awaited_once_with(0.3)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 429, 500, 503])
async def test_async_flags_does_not_retry_other_http_errors(status):
    client = FakeAsyncClient(FakeResponse(status, {"detail": "terminal"}))

    with pytest.raises(APIError):
        await async_flags(
            "project-key",
            "https://example.com",
            timeout=3,
            max_retries=2,
            client=client,
            distinct_id="user-1",
        )

    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_async_remote_config_uses_bearer_auth_and_encodes_flag_key():
    client = FakeAsyncClient(FakeResponse(200, {"color": "blue"}))

    result = await async_remote_config(
        "secret-key",
        "project-key",
        "https://example.com",
        "flag/with spaces?",
        timeout=3,
        client=client,
    )

    assert result == {"color": "blue"}
    method, args, kwargs = client.calls[0]
    assert method == "get"
    assert args == (
        "/api/projects/@current/feature_flags/flag%2Fwith%20spaces%3F/remote_config",
    )
    assert kwargs["params"] == {"token": "project-key"}
    assert kwargs["headers"]["Authorization"] == "Bearer secret-key"


def test_process_response_raises_api_error_without_logging_payload(caplog):
    caplog.set_level(logging.DEBUG, logger="posthog")
    response = FakeResponse(400, {"detail": "password=secret"})

    with pytest.raises(APIError):
        _process_response(response)

    assert "password=secret" not in caplog.text
