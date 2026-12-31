---
pypi/posthog: patch
---

Keep the context active in generator and async generator functions decorated with `@scoped()`. Previously the context closed before the generator's body ran, so its distinct ID and tags were lost or set on the caller's context, and its exceptions weren't captured.
