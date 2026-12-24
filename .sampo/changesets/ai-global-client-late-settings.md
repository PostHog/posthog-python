---
pypi/posthog: patch
---

AI integrations that use the global client now follow `posthog.privacy_mode`, `posthog.before_send` and `posthog.disabled` when you set them after creating the integration. Until now, such a change reached an existing OpenAI, Anthropic, Gemini, LangChain, OpenAI Agents or Claude Agent SDK integration only after the next module-level call, such as `posthog.capture()`. The OpenTelemetry exporter and span processor now also follow `posthog.privacy_mode` when you pass them the global client, and they accept any true value for a client's `privacy_mode`, as the other integrations do. A client that isn't the global client keeps its own settings.

The global client now uses the current `posthog.before_send` for every event it sends, unless you set a `before_send` on the client itself. Setting `client.before_send` to `None` brings the module-level callback back. `posthog.disabled = True` now stops every event of the global client, including exceptions and MCP events, and its remote feature flag requests.

After you replace `posthog.default_client`, an integration that uses the previous one still follows `posthog.privacy_mode` and `posthog.disabled`. The previous client keeps the `before_send` that the last module-level call gave it. Without one, it uses the current `posthog.before_send` once the new global client sends to the same project.

AI events don't replace a `before_send` or `privacy_mode=True` that you set on the global client itself. A module-level call, or creating an integration without a client, still resets both to the module settings. Turning `posthog.privacy_mode` or `posthog.disabled` off again, or changing `posthog.enable_full_ai_capture`, can also take effect only after such a call.
