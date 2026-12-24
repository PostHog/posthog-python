---
pypi/posthog: patch
---

AI integrations that use the global client now follow `posthog.privacy_mode`, `posthog.before_send` and `posthog.disabled` when you set them after creating the integration. Until now, such a change reached an existing OpenAI, Anthropic, Gemini, LangChain, OpenAI Agents or Claude Agent SDK integration only after the next module-level call, such as `posthog.capture()`. The OpenTelemetry exporter and span processor now also follow `posthog.privacy_mode` when you pass them the global client. A client that isn't the global client keeps its own settings. On the global client, a `before_send` or `privacy_mode=True` that you set on the client itself stays in place, and `posthog.disabled = False` doesn't enable a client that was created disabled.
