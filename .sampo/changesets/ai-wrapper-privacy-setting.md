---
pypi/posthog: patch
---

Existing OpenAI, Anthropic, and Gemini wrappers now omit prompts and responses when you enable `posthog.privacy_mode`.
This applies when you use the global client, even if you pass it explicitly.
Separate clients keep their own privacy settings.
