try:
    import anthropic
except ImportError:
    raise ModuleNotFoundError(
        "Please install the Anthropic SDK to use this feature: 'pip install anthropic'"
    )

from typing import Optional

from posthog.ai.anthropic.anthropic import WrappedMessages
from posthog.ai.anthropic.anthropic_async import AsyncWrappedMessages
from posthog.ai.utils import _keep_posthog_client, _resolve_ai_client
from posthog.client import Client as PostHogClient


class AnthropicBedrock(anthropic.AnthropicBedrock):
    """
    A wrapper around the Anthropic Bedrock SDK that automatically sends LLM usage events to PostHog.
    """

    _ph_client: PostHogClient

    def __init__(self, posthog_client: Optional[PostHogClient] = None, **kwargs):
        """
        Args:
            posthog_client: If provided, events will be captured via this client
                instead of the global ``posthog`` client.
            **kwargs: Arguments passed to ``anthropic.AnthropicBedrock``.
        """
        super().__init__(**kwargs)
        self._ph_client = _resolve_ai_client(posthog_client)
        self.messages = WrappedMessages(self)

    copy = _keep_posthog_client(lambda: anthropic.AnthropicBedrock.copy)
    with_options = copy


class AsyncAnthropicBedrock(anthropic.AsyncAnthropicBedrock):
    """
    A wrapper around the Anthropic Bedrock SDK that automatically sends LLM usage events to PostHog.
    """

    _ph_client: PostHogClient

    def __init__(self, posthog_client: Optional[PostHogClient] = None, **kwargs):
        """
        Args:
            posthog_client: If provided, events will be captured via this client
                instead of the global ``posthog`` client.
            **kwargs: Arguments passed to ``anthropic.AsyncAnthropicBedrock``.
        """
        super().__init__(**kwargs)
        self._ph_client = _resolve_ai_client(posthog_client)
        self.messages = AsyncWrappedMessages(self)

    copy = _keep_posthog_client(lambda: anthropic.AsyncAnthropicBedrock.copy)
    with_options = copy


class AnthropicVertex(anthropic.AnthropicVertex):
    """
    A wrapper around the Anthropic Vertex SDK that automatically sends LLM usage events to PostHog.
    """

    _ph_client: PostHogClient

    def __init__(self, posthog_client: Optional[PostHogClient] = None, **kwargs):
        """
        Args:
            posthog_client: If provided, events will be captured via this client
                instead of the global ``posthog`` client.
            **kwargs: Arguments passed to ``anthropic.AnthropicVertex``.
        """
        super().__init__(**kwargs)
        self._ph_client = _resolve_ai_client(posthog_client)
        self.messages = WrappedMessages(self)

    copy = _keep_posthog_client(lambda: anthropic.AnthropicVertex.copy)
    with_options = copy


class AsyncAnthropicVertex(anthropic.AsyncAnthropicVertex):
    """
    A wrapper around the Anthropic Vertex SDK that automatically sends LLM usage events to PostHog.
    """

    _ph_client: PostHogClient

    def __init__(self, posthog_client: Optional[PostHogClient] = None, **kwargs):
        """
        Args:
            posthog_client: If provided, events will be captured via this client
                instead of the global ``posthog`` client.
            **kwargs: Arguments passed to ``anthropic.AsyncAnthropicVertex``.
        """
        super().__init__(**kwargs)
        self._ph_client = _resolve_ai_client(posthog_client)
        self.messages = AsyncWrappedMessages(self)

    copy = _keep_posthog_client(lambda: anthropic.AsyncAnthropicVertex.copy)
    with_options = copy
