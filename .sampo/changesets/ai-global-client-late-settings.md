---
pypi/posthog: patch
---

AI integrations that use the global client now follow `posthog.privacy_mode`, `posthog.before_send` and `posthog.disabled` when you set them after creating the integration. Until now, such a change reached an existing OpenAI, Anthropic, Gemini, LangChain, OpenAI Agents or Claude Agent SDK integration only after the next module-level call, such as `posthog.capture()`. The OpenTelemetry exporter and span processor now also follow `posthog.privacy_mode` when you pass them the global client. A client that isn't the global client keeps its own settings.

The global client now uses the current `posthog.before_send` for every event it sends, unless you set a `before_send` on the client itself. Setting `client.before_send` to `None` brings the module-level callback back. An integration keeps following the module settings after you replace `posthog.default_client`.

AI events don't replace a `before_send` or `privacy_mode=True` that you set on the global client itself. A module-level call, or creating an integration without a client, still resets both to the module settings. Turning `posthog.privacy_mode` or `posthog.disabled` off again, or changing `posthog.enable_full_ai_capture`, can also take effect only after such a call.
