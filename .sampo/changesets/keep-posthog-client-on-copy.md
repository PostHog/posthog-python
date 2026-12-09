---
pypi/posthog: patch
---

`posthog.ai.openai`, `posthog.ai.anthropic`: `copy()` and `with_options()` on the wrapped clients, including Azure, Bedrock and Vertex, now return a client that captures through the same PostHog client as the original. Before, the copy used the global PostHog client and its settings, and created that client if it did not exist yet.
