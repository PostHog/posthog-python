---
pypi/posthog: patch
---

Fix a crash in the OpenAI wrappers when a provider answers without `choices` or `output`. Some OpenAI-compatible providers, such as OpenRouter, report an upstream failure as an HTTP 200 whose body holds only an `error`, and the wrapper raised `TypeError: 'NoneType' object is not iterable` instead of returning that response. The response now reaches the caller, and the `$ai_generation` event is captured with empty output.
