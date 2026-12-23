from __future__ import annotations

import threading

import pytest

import posthog.client as client_module
from posthog.consumer import Consumer
from posthog.poller import Poller
from posthog.utils import _system_context


@pytest.fixture(autouse=True)
def disable_client_atexit_join(monkeypatch):
    monkeypatch.setattr(client_module.atexit, "register", lambda *args, **kwargs: None)


@pytest.fixture(autouse=True)
def clear_system_context_cache():
    # Tests mock the platform lookups, so each test must compute the context afresh.
    _system_context.cache_clear()
    yield
    _system_context.cache_clear()


@pytest.fixture(autouse=True)
def stop_leftover_client_threads():
    # A poller or consumer a test leaves running keeps working during later
    # tests: it calls their patched `posthog.client.get` or capture submitter,
    # and logs into their assertLogs.
    before = set(threading.enumerate())
    yield
    for thread in threading.enumerate():
        if thread in before:
            continue
        if isinstance(thread, Poller):
            thread.stopped.set()
            thread.join(1)
        elif isinstance(thread, Consumer):
            # Pausing drops the consumer's unsent events instead of sending them.
            thread.pause()
            thread.join(1)
