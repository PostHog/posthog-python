---
pypi/posthog: patch
---

Report cache write tokens from OpenAI Agents generation and response spans as `$ai_cache_creation_input_tokens`, and declare them inclusive. Until now they were left out, so PostHog priced them as plain input tokens.
