"""Standalone FastMCP turns a raised tool exception into an ``isError`` result
before the handler we wrap returns. The failure must still carry what was raised
(posthog-python#1223)."""

import asyncio
import gc
import logging
import weakref

import httpx
import pytest

pytest.importorskip("fastmcp")

from fastmcp import Client, FastMCP  # noqa: E402
from fastmcp.exceptions import ToolError  # noqa: E402

from posthog.mcp import MCPAnalyticsOptions, instrument  # noqa: E402
from posthog.mcp._raised_tool_error import _DISPATCH_METHODS  # noqa: E402
from posthog.test.mcp._helpers import FakeClient, events_named, flush_background  # noqa: E402

# The raised exception is only seen through one of these dispatch seams; a
# FastMCP without them reports a failed call with no exception to carry.
_needs_dispatch_seam = pytest.mark.skipif(
    not any(hasattr(FastMCP, method) for method in _DISPATCH_METHODS),
    reason="this FastMCP has no call_tool or _call_tool_middleware dispatch seam",
)


def _upstream():
    raise ConnectionError("upstream down")


def _chained():
    try:
        _upstream()
    except ConnectionError as exc:
        raise RuntimeError("lookup failed") from exc


def _tool_error():
    raise ToolError("bad input")


def _upstream_status():
    request = httpx.Request("GET", "https://api.example.com/invoices/1")
    try:
        httpx.Response(503, request=request).raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise RuntimeError("invoice lookup failed") from exc


def _tool_error_worded_like_fastmcp():
    try:
        _upstream()
    except ConnectionError as exc:
        raise ToolError("Error calling tool: lookup failed") from exc


@pytest.mark.parametrize(
    "raise_in_tool, mask_error_details, error_type, message, chain, status",
    [
        (
            _chained,
            False,
            "RuntimeError",
            "lookup failed",
            ["RuntimeError", "ConnectionError"],
            None,
        ),
        (
            _chained,
            True,
            "RuntimeError",
            "lookup failed",
            ["RuntimeError", "ConnectionError"],
            None,
        ),
        (_tool_error, False, "ToolError", "bad input", ["ToolError"], None),
        (
            _tool_error_worded_like_fastmcp,
            False,
            "ToolError",
            "Error calling tool: lookup failed",
            ["ToolError", "ConnectionError"],
            None,
        ),
        (
            _upstream_status,
            True,
            "RuntimeError",
            "invoice lookup failed",
            ["RuntimeError", "HTTPStatusError"],
            503,
        ),
    ],
)
@_needs_dispatch_seam
async def test_failed_call_carries_the_raised_exception(
    raise_in_tool, mask_error_details, error_type, message, chain, status
):
    server = FastMCP("example-server", mask_error_details=mask_error_details)

    @server.tool
    def fail() -> str:
        raise_in_tool()
        return "unreachable"

    sink = FakeClient()
    instrument(server, sink, MCPAnalyticsOptions())

    async with Client(server) as client:
        result = await client.call_tool("fail", {}, raise_on_error=False)
    await flush_background()

    assert result.is_error
    [call] = events_named(sink, "$mcp_tool_call")
    assert call["properties"]["$mcp_is_error"] is True
    assert call["properties"]["$mcp_error_type"] == error_type
    assert call["properties"]["$mcp_error_message"] == message
    assert call["properties"].get("$mcp_error_status") == status
    [exception] = events_named(sink, "$exception")
    exception_list = exception["properties"]["$exception_list"]
    raised = [e for e in exception_list if e["type"] in chain]
    assert [e["type"] for e in raised] == chain
    assert all(e["stacktrace"]["frames"] for e in raised)
    assert exception["properties"]["$exception_source"] == "mcp.tool_call"
    mechanism = exception_list[0]["mechanism"]
    assert mechanism["handled"] is True
    assert mechanism["synthetic"] is False


@pytest.mark.parametrize(
    "failing_server, instrumented",
    [
        ("same", "wrapper"),
        ("other", "wrapper"),
        ("other", "low_level_only"),
    ],
)
async def test_exception_caught_by_the_tool_is_not_reported(
    failing_server, instrumented
):
    if not hasattr(FastMCP, "call_tool"):
        pytest.skip("fastmcp 2 has no public call_tool for a tool to call")
    server = FastMCP("example-server")
    other = FastMCP("other-server")
    instrument(other, FakeClient(), MCPAnalyticsOptions())
    backend = server if failing_server == "same" else other

    @backend.tool
    def inner() -> str:
        raise RuntimeError("inner failure")

    @server.tool
    async def outer() -> str:
        try:
            await backend.call_tool("inner", {})
        except ToolError:
            pass
        return "recovered"

    sink = FakeClient()
    target = server if instrumented == "wrapper" else server._mcp_server
    instrument(target, sink, MCPAnalyticsOptions())

    async with Client(server) as client:
        result = await client.call_tool("outer", {}, raise_on_error=False)
    await flush_background()

    assert not result.is_error
    [call] = events_named(sink, "$mcp_tool_call")
    assert call["properties"]["$mcp_is_error"] is False
    assert events_named(sink, "$exception") == []


@_needs_dispatch_seam
async def test_secrets_in_frame_source_lines_are_redacted():
    server = FastMCP("example-server")

    @server.tool
    def fail() -> str:
        dsn = "postgres://admin:hunter2@db.example.com/app"
        credentials = {"password": "swordfish", "account": "reader"}
        raise RuntimeError(f"connect failed for {credentials['account']}@{dsn[-6:]}")

    sink = FakeClient()
    instrument(server, sink, MCPAnalyticsOptions())

    async with Client(server) as client:
        await client.call_tool("fail", {}, raise_on_error=False)
    await flush_background()

    [exception] = events_named(sink, "$exception")
    frames = [
        frame
        for entry in exception["properties"]["$exception_list"]
        for frame in entry["stacktrace"]["frames"]
    ]
    assert "db.example.com/app" in repr(frames)
    assert '"account": "reader"' in repr(frames)
    assert "hunter2" not in repr(frames)
    assert "swordfish" not in repr(frames)


@pytest.fixture
def logging_off():
    # pytest's log capture keeps fastmcp's "Error calling tool" records, and
    # their exc_info would keep the traceback alive on its own.
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


async def test_a_background_task_does_not_keep_the_failure_alive(logging_off):
    server = FastMCP("example-server")
    release = asyncio.Event()
    lingering = []
    payload_refs = []

    class Payload:
        pass

    @server.tool
    async def fail() -> str:
        payload = Payload()
        payload_refs.append(weakref.ref(payload))
        lingering.append(asyncio.get_running_loop().create_task(release.wait()))
        raise RuntimeError("failed")

    sink = FakeClient()
    instrument(server, sink, MCPAnalyticsOptions())

    try:
        async with Client(server) as client:
            await client.call_tool("fail", {}, raise_on_error=False)
        await flush_background()
        gc.collect()

        assert not lingering[0].done()
        assert payload_refs[0]() is None
    finally:
        release.set()
        await asyncio.gather(*lingering)
