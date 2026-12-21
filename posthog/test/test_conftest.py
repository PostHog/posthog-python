import subprocess
import sys
import textwrap
from pathlib import Path

import posthog

_REPO_ROOT = Path(posthog.__file__).resolve().parents[1]


def _run_with_test_fixtures(tmp_path: Path, tests: str) -> subprocess.CompletedProcess:
    """Run ``tests`` in a fresh pytest process with this package's conftest fixtures."""
    test_file = tmp_path / "test_isolation_probe.py"
    test_file.write_text(textwrap.dedent(tests))
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "posthog.test.conftest",
            "-p",
            "no:randomly",
            "-p",
            "no:cacheprovider",
            "-q",
            str(test_file),
        ],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_a_consumer_a_test_starts_does_not_outlive_it(tmp_path):
    # A consumer left running sends its queued events into whichever later test
    # has the submitter patched, and logs into that test's assertLogs.
    result = _run_with_test_fixtures(
        tmp_path,
        """
        import threading
        from unittest import mock

        from posthog.client import Client
        from posthog.consumer import Consumer


        def test_leaves_an_event_queued():
            with mock.patch("posthog.consumer._send_v1_batch"):
                client = Client("test-key", flush_interval=60)
                client.capture("left behind", distinct_id="distinct_id")


        def test_runs_without_an_earlier_tests_consumer():
            assert not [
                thread
                for thread in threading.enumerate()
                if isinstance(thread, Consumer)
            ]
        """,
    )

    assert result.returncode == 0, result.stdout + result.stderr
