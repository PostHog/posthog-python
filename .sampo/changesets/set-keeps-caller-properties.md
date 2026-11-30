---
pypi/posthog: patch
---
`set()` and `set_once()` no longer add `$context_tags` to the properties dict you pass them when called inside a context.
