---
pypi/posthog: patch
---

Existing integrations using the global client now omit prompts and responses when you enable `posthog.privacy_mode`.
This covers OpenAI, Anthropic, Gemini, LangChain, OpenAI Agents, and the Claude Agent SDK.

When a LangChain agent starts in privacy mode, PostHog leaves `_posthog_root_input` empty in checkpoints.
It also skips separate `$exception` events even with exception autocapture on.
