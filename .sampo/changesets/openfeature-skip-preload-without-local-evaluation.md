---
pypi/openfeature-provider-posthog: patch
---

`initialize()` no longer preloads flag definitions when the client has `enable_local_evaluation=False`. With posthog's change to make that setting turn local evaluation off, the preload would only log a warning.
