---
pypi/posthog: patch
---

Existing AI integrations now omit prompts and responses from events when you enable `posthog.privacy_mode`.
This applies to OpenAI, Anthropic, Gemini, LangChain, OpenAI Agents, and the Claude Agent SDK when they use the global client.
Passing the global client explicitly works the same way.
Separate clients keep their own privacy settings.

When an agent starts in privacy mode, PostHog's LangChain middleware leaves `_posthog_root_input` empty in its checkpoints.
The LangChain integration also skips separate `$exception` events, even with exception autocapture on.
