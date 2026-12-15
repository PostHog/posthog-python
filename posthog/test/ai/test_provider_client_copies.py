import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("anthropic")
pytest.importorskip("openai")

from posthog.ai.anthropic import (  # noqa: E402
    Anthropic,
    AnthropicBedrock,
    AnthropicVertex,
    AsyncAnthropic,
    AsyncAnthropicBedrock,
    AsyncAnthropicVertex,
)
from posthog.ai.openai import (  # noqa: E402
    AsyncAzureOpenAI,
    AsyncOpenAI,
    AzureOpenAI,
    OpenAI,
)

_BEDROCK = {
    "aws_access_key": "test-key",
    "aws_secret_key": "test-secret",
    "aws_region": "us-east-1",
}
_VERTEX = {
    "region": "us-east5",
    "project_id": "test-project",
    "access_token": "test-token",
}
_AZURE = {
    "api_key": "test-key",
    "azure_endpoint": "https://example.openai.azure.com",
    "api_version": "2024-02-01",
}

_WRAPPERS = [
    (Anthropic, {"api_key": "test-key"}),
    (AsyncAnthropic, {"api_key": "test-key"}),
    (AnthropicBedrock, _BEDROCK),
    (AsyncAnthropicBedrock, _BEDROCK),
    (AnthropicVertex, _VERTEX),
    (AsyncAnthropicVertex, _VERTEX),
    (OpenAI, {"api_key": "test-key"}),
    (AsyncOpenAI, {"api_key": "test-key"}),
    (AzureOpenAI, _AZURE),
    (AsyncAzureOpenAI, _AZURE),
]

_CLONES = {
    "copy": lambda client: client.copy(timeout=5),
    "with_options": lambda client: client.with_options(timeout=5),
    "chained": lambda client: client.with_options(timeout=5).copy(max_retries=2),
}


@pytest.mark.parametrize(
    "client_type, client_kwargs",
    _WRAPPERS,
    ids=[client_type.__name__ for client_type, _ in _WRAPPERS],
)
@pytest.mark.parametrize("clone", _CLONES.values(), ids=_CLONES.keys())
def test_copy_keeps_posthog_client(client_type, client_kwargs, clone):
    posthog_client = MagicMock()
    client = client_type(posthog_client=posthog_client, **client_kwargs)

    with patch("posthog.ai.utils.setup") as global_setup:
        copied = clone(client)

    assert type(copied) is client_type
    assert copied._ph_client is posthog_client
    global_setup.assert_not_called()


def test_copy_keeps_disabled_capture():
    client = Anthropic(api_key="test-key", posthog_client=object())

    assert client.with_options(timeout=5)._ph_client is client._ph_client


def test_wrappers_import_when_the_sdk_client_has_no_copy():
    script = (
        "import anthropic\n"
        "del anthropic.AnthropicVertex.copy, anthropic.AsyncAnthropicVertex.copy\n"
        "import posthog.ai.anthropic\n"
    )

    subprocess.run([sys.executable, "-c", script], check=True, capture_output=True)


def test_failed_copy_does_not_leak_client():
    client = Anthropic(api_key="test-key", posthog_client=MagicMock())

    with pytest.raises(ValueError):
        client.copy(default_headers={}, set_default_headers={})

    with patch("posthog.ai.utils.setup") as global_setup:
        assert Anthropic(api_key="test-key")._ph_client is global_setup.return_value
