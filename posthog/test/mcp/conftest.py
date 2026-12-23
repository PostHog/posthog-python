"""Split the MCP test suite by installed MCP SDK major.

The suite runs against both majors in CI — the ``tests-mcp`` matrix has a
``mcp>=1.30,<2`` leg and two ``mcp>=2.2,<3`` legs, with and without standalone
FastMCP 4 (the main ``tests`` matrix also exercises the v1 side incidentally).
Files coupled to one
major's seams import symbols the other major doesn't ship, so they are excluded
from *collection* (a skip marker can't help — the failure is at import time).
Version-agnostic files (units, truncation, session tokens, PostHogMCP, ids)
collect under both majors.
"""

import logging

import pytest

from posthog.mcp.logger import set_logger
from posthog.test.mcp._helpers import MCP_MAJOR

_V1_ONLY = [
    # module-level `from mcp.server.fastmcp import ...` / v1 request_handlers seams
    "test_fastmcp.py",
    "test_fastmcp_v2.py",
    "test_features_m4.py",
    "test_feedback.py",
    "test_lowlevel.py",
    "test_minted_handle_custom_events.py",
    "test_review_fixes.py",
    # module-level `from mcp.server.fastmcp import ...` / v1 request_handlers seams
    "test_virtual_tools.py",
]

_V2_ONLY = [
    # module-level `from mcp.server.mcpserver import ...` / v2 handler seams
    "test_v2_mcpserver.py",
    "test_v2_lowlevel.py",
    "test_v2_wire_dual_era.py",
    "test_fastmcp_v4.py",
]

collect_ignore = _V2_ONLY if MCP_MAJOR < 2 else _V1_ONLY


class _OtherMajorModule(pytest.Module):
    def collect(self):
        pytest.skip(
            f"needs MCP SDK {1 if MCP_MAJOR >= 2 else 2}.x; "
            f"mcp {MCP_MAJOR}.x is installed",
            allow_module_level=True,
        )


def pytest_pycollect_makemodule(module_path, parent):
    # Naming a file on the command line bypasses `collect_ignore`; skip it
    # before its import fails on the other major's seams.
    if module_path.name in collect_ignore:
        return _OtherMajorModule.from_parent(parent, path=module_path)
    return None


@pytest.fixture(autouse=True)
def _reset_process_logging():
    # `instrument(..., logger=...)` installs a process-wide logger, and a
    # PostHog client sets the `posthog` logger level. Reset both so a later
    # test never logs into an earlier test's callback or level.
    loggers = [logging.getLogger("posthog"), logging.getLogger("posthog.mcp")]
    levels = [logger.level for logger in loggers]
    disabled = logging.root.manager.disable
    yield
    set_logger(None)
    for logger, level in zip(loggers, levels):
        logger.setLevel(level)
    logging.disable(disabled)
