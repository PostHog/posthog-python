---
pypi/posthog: patch
---

`posthog.ai.langchain`: capture cache read, cache write and reasoning tokens for OpenAI flex and priority calls. langchain-openai prefixes these counts with the service tier (such as `flex_cache_read`), so the handler left them out.
