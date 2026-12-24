---
pypi/posthog: patch
---

AI integrations that use the global client now follow `posthog.privacy_mode`, `posthog.before_send` and `posthog.disabled` when you set them after creating the integration. Until now, such a change reached an existing OpenAI, Anthropic, Gemini, LangChain, OpenAI Agents or Claude Agent SDK integration only after the next module-level call, such as `posthog.capture()`. The OpenTelemetry exporter and span processor now also follow `posthog.privacy_mode` when you pass them the global client. A client that you create yourself keeps its own settings, and `posthog.privacy_mode = False` doesn't turn off privacy mode on a client that has it on.
