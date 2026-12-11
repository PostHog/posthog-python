import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from posthog import AsyncClient, Client


@pytest.fixture
def remote_config_server():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers.get("Authorization")))
            body = json.dumps({"configured": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=lambda: server.serve_forever(poll_interval=0.01), daemon=True
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def read_payload(client_type, host, key):
    if client_type == "sync":
        client = Client(
            "test-project",
            secret_key="test-secret",
            host=host,
            enable_local_evaluation=False,
            send=False,
        )
        try:
            return client.get_remote_config_payload(key)
        finally:
            client.shutdown()

    async def read_async_payload():
        client = AsyncClient(
            "test-project", secret_key="test-secret", host=host, send=False
        )
        try:
            return await client.get_remote_config_payload(key)
        finally:
            await client.shutdown()

    return asyncio.run(read_async_payload())


@pytest.mark.parametrize("client_type", ["sync", "async"])
@pytest.mark.parametrize("host_path", ["", "/posthog"])
@pytest.mark.parametrize(
    "key, segment",
    [
        ("test-flag", "test-flag"),
        ("a/b?c#d e", "a%2Fb%3Fc%23d%20e"),
        ("50%", "50%25"),
        ("a%2Fb", "a%252Fb"),
        ("café", "caf%C3%A9"),
        ("../../../users/@me/#", "..%2F..%2F..%2Fusers%2F%40me%2F%23"),
    ],
)
def test_remote_config_key_stays_in_one_path_segment(
    remote_config_server, client_type, host_path, key, segment
):
    host, requests = remote_config_server

    assert read_payload(client_type, host + host_path, key) == {"configured": True}
    assert requests == [
        (
            f"{host_path}/api/projects/@current/feature_flags/{segment}/remote_config?token=test-project",
            "Bearer test-secret",
        )
    ]


@pytest.mark.parametrize("client_type", ["sync", "async"])
@pytest.mark.parametrize("host_path", ["", "/posthog"])
@pytest.mark.parametrize("key", ["", ".", ".."])
def test_remote_config_rejects_empty_and_dot_segments(
    remote_config_server, client_type, host_path, key
):
    host, requests = remote_config_server

    assert read_payload(client_type, host + host_path, key) is None
    assert requests == []
    assert read_payload(client_type, host + host_path, "test-flag") == {
        "configured": True
    }
    assert len(requests) == 1


@pytest.fixture
def remote_config_body_server():
    state = {"body": b"{}"}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = state["body"]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=lambda: server.serve_forever(poll_interval=0.01), daemon=True
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("client_type", ["sync", "async"])
@pytest.mark.parametrize(
    "body, payload",
    [
        ("{}", {}),
        ('{"foo":["bar","baz"]}', {"foo": ["bar", "baz"]}),
        ('"{ \\"foo\\":[\\"bar\\",\\"baz\\"]}"', {"foo": ["bar", "baz"]}),
        ('"[1,2]"', [1, 2]),
        ('"123"', 123),
        ('["{\\"a\\":1}"]', ['{"a":1}']),
    ],
)
def test_remote_config_body_decodes_to_the_payload(
    remote_config_body_server, client_type, body, payload
):
    host, state = remote_config_body_server
    state["body"] = body.encode()

    assert read_payload(client_type, host, "test-flag") == payload


@pytest.mark.parametrize("client_type", ["sync", "async"])
@pytest.mark.parametrize(
    "body, payload",
    [
        ('"hello world"', "hello world"),
        ('"{broken"', "{broken"),
        ('""', ""),
    ],
)
def test_remote_config_string_that_is_not_json_comes_back_unchanged(
    remote_config_body_server, client_type, body, payload
):
    host, state = remote_config_body_server
    state["body"] = body.encode()

    assert read_payload(client_type, host, "test-flag") == payload
