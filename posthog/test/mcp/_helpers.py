"""Shared test helpers for the posthog.mcp suite.

Kept in one place (OnceAndOnlyOnce) so the fake client and the fire-and-forget
flush logic can't drift between the FastMCP, low-level, PostHogMCP, and M4 tests.
"""

import asyncio
import concurrent.futures
import importlib.metadata
import threading

import pytest

MCP_MAJOR = int(importlib.metadata.version("mcp").split(".")[0])
"""Installed MCP SDK major. The suite runs under both 1.x and 2.x in CI; use
this (and ``conftest.collect_ignore``) to scope tests coupled to one major."""


# Bounds super-linear work, not speed: a test marked with this scans input that
# takes well under a second, so a slow runner passes and only a quadratic or
# backtracking regression reaches the bound.
guards_super_linear_work = pytest.mark.timeout(60)


class FakeClient:
    """Records capture() calls instead of sending them."""

    def __init__(self):
        self.events = []
        self.event_counts_at_flush = []

    def capture(
        self,
        event,
        distinct_id=None,
        properties=None,
        timestamp=None,
        uuid=None,
        **kwargs,
    ):
        self.events.append(
            {
                "event": event,
                "distinct_id": distinct_id,
                "properties": properties or {},
                "options": kwargs.get("options") or {},
            }
        )
        return None

    def flush(self, timeout_seconds=10):
        self.event_counts_at_flush.append(len(self.events))


# Bounds a wait that only a deadlock would exhaust, so the test fails instead of hanging.
DEADLOCK_SECONDS = 10


class StalledFlushClient(FakeClient):
    """Its flush blocks until ``release`` is set; ``stalled()`` returns once a
    flush has entered it."""

    def __init__(self, release, error=None):
        super().__init__()
        self._release = release
        self._error = error
        self._loop = asyncio.get_running_loop()
        self._entered: "asyncio.Queue[None]" = asyncio.Queue()
        self._flush_threads: "list[threading.Thread]" = []

    def flush(self, timeout_seconds=10):
        self._flush_threads.append(threading.current_thread())
        self._loop.call_soon_threadsafe(self._entered.put_nowait, None)
        # Outlasts every test's own DEADLOCK_SECONDS wait, so a test that needs the
        # release fails on its deadline before this fake gives up and unblocks.
        self._release.wait(timeout=2 * DEADLOCK_SECONDS)
        if self._error is not None:
            raise self._error

    async def stalled(self):
        await asyncio.wait_for(self._entered.get(), DEADLOCK_SECONDS)

    def join_flushes(self):
        """Wait until every thread that entered this client's flush has
        finished, so whatever it does after the flush returns has happened."""
        for thread in self._flush_threads:
            thread.join(timeout=DEADLOCK_SECONDS)
            assert not thread.is_alive()


def join_flush_threads():
    """Wait until every client flush thread has finished, so whatever it does
    after the client's flush returns has happened."""
    for thread in threading.enumerate():
        if thread.name == "posthog-mcp-flush":
            thread.join(timeout=DEADLOCK_SECONDS)
            assert not thread.is_alive()


async def flush_background():
    """Let fire-and-forget capture tasks run to completion."""
    import posthog.mcp._instrumentation as instr

    loop = asyncio.get_running_loop()
    for _ in range(10):
        await asyncio.sleep(0)
        pending = []
        for task in list(instr._BACKGROUND_TASKS):
            if isinstance(task, asyncio.Task) and task.get_loop() is loop:
                pending.append(task)
            elif isinstance(task, concurrent.futures.Future):
                pending.append(asyncio.wrap_future(task))
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    await asyncio.sleep(0)


def events_named(source, name):
    """Captured events with the given name. ``source`` may be a ``FakeClient``
    (reads ``.events``) or a raw list of event dicts (PostHogMCP tests)."""
    events = source.events if hasattr(source, "events") else source
    return [e for e in events if e["event"] == name]


def structured_content(result):
    """A ``CallToolResult``'s structured half: ``structuredContent`` on MCP SDK
    1.x models, ``structured_content`` on 2.x (same wire field). Read the field
    itself rather than the camelCase spelling, which 2.x only resolves once
    standalone FastMCP 4's compatibility shim has been imported."""
    for attr in ("structured_content", "structuredContent"):
        if hasattr(result, attr):
            return getattr(result, attr)
    raise AssertionError("no structured content attribute")


def listed_uris(response):
    """The uris a captured ``$mcp_resources_list`` response advertises, whether it
    listed static resources or templates."""
    listed = response.get("resources") or response.get("resourceTemplates") or []
    return [item.get("uri") or item.get("uriTemplate") for item in listed]
