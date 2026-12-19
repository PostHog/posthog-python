from __future__ import annotations

import pytest

import posthog.client as client_module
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
